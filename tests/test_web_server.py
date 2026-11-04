"""网页表现层的离线用例：坐标归一、``/api/geocode`` 边界、静态服务的安全边界。

对应 6C.4 ~ 6C.11 里**能在没有浏览器的情况下断言**的那部分。
"卡片真的画出来了""手机真的不横向溢出"这类必须看 DOM 的，交给
``examples/web_ui_smoke.py``（它用真浏览器跑，并且 ``--no-map`` 专门验降级）。

这里守的三件事：

1. **坐标只有一种形态进地图**：项目里 ``find_stay`` 给 ``{"lat","lng"}``、
   ``search_hotels`` 给 ``"lat,lng"`` 字符串（契约 6.5 / 6.7 各自的历史），
   前端不该去猜。``_point_from_poi`` 是唯一的归一入口。
2. **配额要有闸**：``place/v1/search`` 个人开发者日额度只有 200 次，
   一次请求必须能截断，而且**失败也要缓存**（否则刷新页面就再打一遍）。
3. **静态服务不能成为任意文件读取入口**：``web/`` 之外的路径、白名单外的后缀
   一律 404 —— ``.env`` 里躺着两把 Key。
"""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import web_server
from agent_harness import Config
from agent_harness.tools import _baidu

#: 测试里的本地请求**不能走系统代理**（本机配了 HTTP 代理，走代理会连不上 127.0.0.1）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ======================================================================
# 夹具
# ======================================================================


@pytest.fixture
def session() -> web_server.AgentSession:
    """一个 demo 会话：不连大模型、不写任何真实会话文件。"""
    return web_server.AgentSession(Config(api_key="test-key"), demo=True)


@pytest.fixture
def live_server(session):
    """在随机端口起一个真的 HTTP 服务（静态资源与路径穿越只能这么测）。"""
    original = getattr(web_server.Handler, "session", None)
    web_server.Handler.session = session
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        if original is None:
            del web_server.Handler.session
        else:
            web_server.Handler.session = original


def _get(url: str) -> tuple[int, str, str]:
    """返回 ``(状态码, Content-Type, 正文)``；4xx/5xx 不抛异常。"""
    try:
        with _OPENER.open(url, timeout=10) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode(
                "utf-8", "replace"
            )
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), ""


# ======================================================================
# 1. 坐标归一
# ======================================================================


def test_point_from_poi_reads_object_location():
    """``find_stay`` 的口径：``location`` 是对象。"""
    point = web_server._point_from_poi(
        "宽窄巷子", {"location": {"lat": 30.663831, "lng": 104.05364}}
    )
    assert point == {"name": "宽窄巷子", "lat": 30.663831, "lng": 104.05364}


def test_point_from_poi_reads_string_location():
    """``search_hotels`` 的口径：``location`` 是 ``"纬度,经度"`` 字符串。"""
    point = web_server._point_from_poi("某酒店", {"location": "30.670147,104.052220"})
    assert point is not None
    assert point["lat"] == pytest.approx(30.670147)
    assert point["lng"] == pytest.approx(104.052220)


def test_point_from_poi_accepts_string_location_outside_dict():
    """geocoder 那条路会把 ``location`` 直接包成 ``{"location": {...}}``。"""
    point = web_server._point_from_poi("成都", {"location": {"lat": "30.57", "lng": "104.06"}})
    assert point is not None
    assert (point["lat"], point["lng"]) == (30.57, 104.06)


@pytest.mark.parametrize(
    "item",
    [
        {},
        {"location": None},
        {"location": {}},
        {"location": {"lat": None, "lng": 104.0}},
        {"location": {"lat": "abc", "lng": "def"}},
        {"location": "not-a-coordinate"},
        "not-a-dict",
        None,
    ],
)
def test_point_from_poi_rejects_incomplete_input(item):
    """缺一半、不是数字、不是坐标 —— 一律返回 ``None``，让调用方走降级。"""
    assert web_server._point_from_poi("x", item) is None


@pytest.mark.parametrize(
    "lat,lng",
    [(91.0, 104.0), (-91.0, 104.0), (30.0, 181.0), (30.0, -181.0)],
)
def test_point_from_poi_rejects_out_of_range(lat, lng):
    """越界坐标说明"经纬度写反了"或有脏数据 —— 画上去会指到海里去。"""
    assert web_server._point_from_poi("x", {"location": {"lat": lat, "lng": lng}}) is None


def test_point_from_poi_rounds_to_six_decimals():
    """与 ``format_lat_lng`` 的口径一致：6 位小数（约 0.1 米，够用且不冗余）。"""
    point = web_server._point_from_poi("x", {"location": {"lat": 30.123456789, "lng": 104.987654321}})
    assert point is not None
    assert point["lat"] == 30.123457
    assert point["lng"] == 104.987654


# ======================================================================
# 2. /api/geocode 的边界
# ======================================================================


def test_geocode_requires_city(session):
    """没有城市就解析不出坐标（"人民公园"全国几十个），如实报错而不是瞎猜。"""
    result = session.geocode_places("", ["人民公园"])
    assert result["ok"] is False
    assert result["points"] == []


def test_geocode_empty_places_is_not_an_error(session):
    assert session.geocode_places("成都", []) == {"ok": True, "points": []}


def test_geocode_deduplicates_and_strips(session, monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(
        session,
        "_lookup_coords",
        lambda city, name: (seen.append(name) or {"name": name, "lat": 1.0, "lng": 2.0}),
    )
    result = session.geocode_places("成都", ["宽窄巷子", " 宽窄巷子 ", "", None, "锦里"])
    assert seen == ["宽窄巷子", "锦里"]
    assert [p["name"] for p in result["points"]] == ["宽窄巷子", "锦里"]


def test_geocode_truncates_to_quota_guard(session, monkeypatch):
    """超过上限就截断并说明 —— 配额只有 200 次/天，不能一次排 30 个点。"""
    monkeypatch.setattr(
        session, "_lookup_coords", lambda city, name: {"name": name, "lat": 1.0, "lng": 2.0}
    )
    places = [f"地点{i}" for i in range(web_server.MAX_GEOCODE_PLACES + 5)]
    result = session.geocode_places("成都", places)
    assert result["truncated"] is True
    assert len(result["points"]) == web_server.MAX_GEOCODE_PLACES
    assert "hint" in result


def test_geocode_caches_failures_too(session, monkeypatch):
    """**失败也缓存**：一个查不到的地名不该每次刷新页面都再打一次配额。"""
    calls: list[str] = []

    def fake_lookup(city: str, name: str) -> dict:
        calls.append(name)
        return {"name": name, "error": "没有匹配到该地点"}

    monkeypatch.setattr(session, "_lookup_coords", fake_lookup)
    first = session.geocode_places("成都", ["不存在的地方"])
    second = session.geocode_places("成都", ["不存在的地方"])

    assert len(calls) == 1, "第二次应该命中缓存"
    assert first == second
    assert first["points"][0]["error"]


def test_geocode_without_key_reports_structured_error(session):
    """没配 Key 时每个点都带 ``error``，前端据此显示"地图未启用"而不是空白。"""
    result = session.geocode_places("成都", ["宽窄巷子"])
    assert result["ok"] is True
    assert result["points"][0]["name"] == "宽窄巷子"
    assert "BAIDU_MAP_AK" in result["points"][0]["error"]


def test_geocode_prefers_geocoder_and_skips_poi(session, monkeypatch):
    """地理编码命中时**不许**再打 POI 搜索。

    顺序是配额决定的：``geocoder`` 6000 次/日，``place`` 只有 200 次/日
    （个人开发者）。一次行程 9 个点，走 POI 就是 9 次 —— 用户实测过
    "测试时配额很快就用完了"（2026-10-18）。这条用例把顺序钉死。
    """
    monkeypatch.setattr(_baidu, "get_key", lambda: "fake-key")
    calls: list[str] = []

    def fake_geocode(address: str):
        calls.append("geocode")
        return {"status": 0, "result": {"location": {"lat": 30.5, "lng": 104.0}}}, None

    def fake_poi(*args, **kwargs):
        calls.append("poi")
        return {"status": 0, "data": []}, None

    monkeypatch.setattr(_baidu, "geocode", fake_geocode)
    monkeypatch.setattr(_baidu, "poi_search", fake_poi)

    point = session.geocode_places("成都", ["某地"])["points"][0]
    assert (point["lat"], point["lng"]) == (30.5, 104.0)
    assert calls == ["geocode"], f"不该碰 POI 那个 200/日 的池子，实际调用：{calls}"


def test_geocode_falls_back_to_poi_when_geocoder_misses(session, monkeypatch):
    """地理编码没给坐标时，退到 POI 搜索兜底 —— 兜底方向可以慢，但不能没有。"""
    monkeypatch.setattr(_baidu, "get_key", lambda: "fake-key")
    monkeypatch.setattr(
        _baidu, "geocode", lambda address: ({"status": 0, "result": {}}, None)
    )
    monkeypatch.setattr(
        _baidu,
        "poi_search",
        lambda *a, **k: (
            {"status": 0, "data": [{"location": {"lat": 30.6, "lng": 104.1}}]},
            None,
        ),
    )
    point = session.geocode_places("成都", ["某地"])["points"][0]
    assert point["name"] == "某地"
    assert (point["lat"], point["lng"]) == (30.6, 104.1)


def test_geocode_treats_nonzero_status_as_failure(session, monkeypatch):
    """腾讯的错误码在 body 的 ``status`` 里，HTTP 200 不代表成功。"""
    monkeypatch.setattr(_baidu, "get_key", lambda: "fake-key")
    monkeypatch.setattr(
        _baidu, "poi_search", lambda *a, **k: ({"status": 121, "message": "quota"}, None)
    )
    monkeypatch.setattr(
        _baidu, "geocode", lambda address: ({"status": 121, "message": "quota"}, None)
    )
    point = session.geocode_places("成都", ["宽窄巷子"])["points"][0]
    assert "error" in point
    assert "121" in point["error"]


# ======================================================================
# 3. 静态服务与安全边界
# ======================================================================


@pytest.mark.parametrize(
    "path,content_type",
    [
        ("/", "text/html"),
        ("/index.html", "text/html"),
        ("/app.js", "text/javascript"),
        ("/cards.js", "text/javascript"),
        ("/map.js", "text/javascript"),
    ],
)
def test_static_assets_are_served(live_server, path, content_type):
    status, ctype, body = _get(live_server + path)
    assert status == 200
    assert ctype.startswith(content_type)
    assert body.strip(), "静态资源不该是空的"


@pytest.mark.parametrize(
    "path",
    [
        "/../.env",
        "/%2e%2e/.env",
        "/../web_server.py",
        "/../../README.md",
        "/nope.js",
        "/index.html.bak",
        "/.env",
    ],
)
def test_static_serving_refuses_escape_and_unknown_suffix(live_server, path):
    """``.env`` 里有两把 Key —— 这个服务没有理由能读到它，也没有理由读源码。"""
    status, _ctype, _body = _get(live_server + path)
    assert status == 404


def test_resolve_static_blocks_escape_even_with_allowed_suffix(monkeypatch):
    """**这条才是路径穿越的真正守门人**。

    走真实 HTTP 请求时，``/../README.md`` 会先被后缀白名单（``.md`` 不在里面）
    挡掉 —— 路径检查那一行**从来没被执行过**。为了单独验证它，
    这里临时把 ``.md`` 加进白名单：如果 ``is_relative_to`` 那一行被删掉，
    ``resolve_static("../README.md")`` 就会返回项目根的 README，断言立刻红。
    """
    monkeypatch.setitem(web_server._CONTENT_TYPES, ".md", "text/markdown")

    assert (web_server.ROOT / "README.md").is_file(), "前提：项目根要有 README.md"
    assert web_server.resolve_static("../README.md") is None
    assert web_server.resolve_static("../../README.md") is None
    # 正常文件仍然放行（别把防护写成"全拒绝"）
    assert web_server.resolve_static("index.html") is not None


def test_resolve_static_rejects_empty_and_directory():
    assert web_server.resolve_static("") is None
    assert web_server.resolve_static(".") is None
    assert web_server.resolve_static("nope.js") is None


def test_api_state_exposes_tool_list_and_map_key_flag(live_server):
    status, _ctype, body = _get(live_server + "/api/state")
    assert status == 200
    data = json.loads(body)
    assert len(data["tools"]) >= 15, "工具清单应完整（前端要展示）"
    assert "map_key" in data
    # 离线夹具把 Key 摘掉了，所以这里一定是空串 —— 前端据此走降级
    assert data["map_key"] == ""
    assert data["demo"] is True


def test_api_state_reports_configured_key(live_server, monkeypatch):
    monkeypatch.setattr(_baidu, "get_js_key", lambda: "fake-key-for-test")
    _status, _ctype, body = _get(live_server + "/api/state")
    assert json.loads(body)["map_key"] == "fake-key-for-test"


def test_api_state_never_exposes_server_side_key(live_server, monkeypatch):
    """服务端 AK 绝不能进前端 —— 它绑 IP 白名单，泄露等于白送配额。

    底图要的是**浏览器端** AK（靠 Referer 白名单约束），两者是不同的 Key。
    这里同时给两个值，断言只有 ``get_js_key`` 那个会被下发。
    """
    monkeypatch.setattr(_baidu, "get_key", lambda: "server-secret-for-test")
    monkeypatch.setattr(_baidu, "get_js_key", lambda: "js-key-for-test")
    _status, _ctype, body = _get(live_server + "/api/state")
    data = json.loads(body)
    assert data["map_key"] == "js-key-for-test"
    assert "server-secret-for-test" not in body


def test_api_state_hides_real_model_name_in_demo_mode(live_server):
    """演示模式不许把真模型名摆出来。

    踩过的坑：徽章上并排是 `deepseek-v4-flash` 与「演示模式（假模型）」，
    读起来像"在用 deepseek 跑，只是走了演示" —— 实际一个模型都没调用。
    真模型名与假模型并排，等于没说清。
    """
    _status, _ctype, body = _get(live_server + "/api/state")
    data = json.loads(body)
    assert data["demo"] is True
    assert data["model"] == web_server.DEMO_MODEL_LABEL
    # 用配置默认值对照，不写死模型名 —— 换模型时这条断言仍然成立
    assert data["model"] != Config(api_key="test-key").model


def test_api_state_keeps_real_model_name_outside_demo():
    """真模型模式必须报真名 —— 上一条的反面，防止把标签写死。"""
    real = web_server.AgentSession(Config(api_key="test-key"), demo=False)
    data = real.state()
    assert data["demo"] is False
    assert data["model"] == real.config.model
    assert data["model"] != web_server.DEMO_MODEL_LABEL


def test_geocode_endpoint_rejects_bad_json(live_server):
    request = urllib.request.Request(
        live_server + "/api/geocode",
        data=b"{not json",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        _OPENER.open(request, timeout=10)
        pytest.fail("坏 JSON 应该返回 400")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400


def test_index_html_loads_all_three_scripts():
    """页面引用的脚本必须都存在 —— 少一个就是"打开是白屏"，而且不报错。

    这条防的是"改了文件名、忘了改引用"这类低级失效：Python 侧完全无感知。
    """
    root = web_server.WEB_DIR
    html = (root / "index.html").read_text(encoding="utf-8")
    for name in ("map.js", "cards.js", "app.js"):
        assert f'src="/{name}"' in html, f"index.html 缺少对 {name} 的引用"
        assert (root / name).is_file(), f"引用了不存在的 {name}"


def test_index_html_has_no_inline_map_key():
    """**前端不能出现任何可用 Key**：Key 只能运行时从 ``/api/state`` 取。

    腾讯 Key 的形态是五段用 ``-`` 连起来的短串；出现 ``key=<这种东西>``
    就说明有人把 Key 写进代码了 —— 这类泄漏在本地演示里看不出来，
    一旦把仓库交出去（作业、开源）就收不回了。
    """
    pattern = re.compile(r"key=[A-Za-z0-9]{4,}-[A-Za-z0-9]{4,}")
    for name in ("index.html", "app.js", "cards.js", "map.js"):
        text = (web_server.WEB_DIR / name).read_text(encoding="utf-8")
        assert not pattern.search(text), f"{name} 里出现了疑似硬编码的地图 Key"

    # SDK 地址里的 key 必须来自变量拼接，不是字面量
    map_js = (web_server.WEB_DIR / "map.js").read_text(encoding="utf-8")
    assert "encodeURIComponent(key)" in map_js


def test_demo_script_invokes_real_tools():
    """演示脚本必须真的排得出工具调用 —— 否则"Agent 会调工具"演不出来。

    这里**只看脚本结构，不真跑**：脚本第一步是联网的 ``get_weather``，
    真跑会让这条用例依赖网络与配额，而它想守的只是"脚本里有没有工具调用"。
    """
    session = web_server.AgentSession(Config(api_key="test-key"), demo=True)
    llm = session._make_llm()
    calls = [
        call
        for item in getattr(llm, "_queue", [])
        for call in (getattr(item, "tool_calls", None) or [])
    ]
    names = [call.name for call in calls]
    assert names, "演示脚本里一个工具调用都没有"
    assert names[0] == "get_weather"
    assert "plan_itinerary" in names, "演示必须能演出行程卡片"
    assert "estimate_budget" in names


def test_demo_script_includes_hotels_only_with_map_key(monkeypatch):
    """没有地图 Key 时不把 ``search_hotels`` 排进脚本。

    它一定返回错误，排进去只会让事件流多一条红色失败记录 —— 对新用户不友好。
    """
    session = web_server.AgentSession(Config(api_key="test-key"), demo=True)
    without = [
        call.name
        for item in getattr(session._make_llm(), "_queue", [])
        for call in (getattr(item, "tool_calls", None) or [])
    ]
    assert "search_hotels" not in without

    monkeypatch.setattr(_baidu, "get_key", lambda: "fake-key")
    with_key = [
        call.name
        for item in getattr(session._make_llm(), "_queue", [])
        for call in (getattr(item, "tool_calls", None) or [])
    ]
    assert "search_hotels" in with_key


def test_reset_demo_script_clears_loop_counters(session):
    """``_reset_demo_script`` 必须连历史一起清 —— 这正是"第二次演示就撞死循环"的根因。

    ``Harness._call_counts`` 是**跨轮累积**的；演示脚本固定，第二次提问时
    同一个 ``get_weather(成都,3)`` 的计数已经是 2，直接触发 ``loop_detected``。
    所以这里直接断言修复点：重置后计数与消息都回到初始状态。
    """
    session.harness._call_counts[("get_weather", '{"location": "成都"}')] = 5
    session.harness.reset()
    session.harness._call_counts[("get_weather", '{"location": "成都"}')] = 5

    session._reset_demo_script()

    assert session.harness._call_counts == {}
    assert len(session.harness.messages) == 1
    assert session.harness.messages[0].role == "system"
    assert getattr(session.llm, "remaining", 0) > 0, "脚本也要重新装满"
