"""``GET /api/route`` 的离线用例：**地图上那条线到底是不是真路**。

这个接口是"把路线呈现给用户"的唯一入口，它有三个容易做错的地方，各自对应一类故障：

1. **点序**：接口的 ``from`` / ``to`` 是 ``纬度,经度``，而百度返回的 ``path`` 是
   ``经度,纬度``（在 ``_baidu.parse_path`` 里换）。这里守"只认一种入参写法"，
   以及"把 104 当纬度会被拦下"。
2. **失败不能当成功**：额度用尽（``302``）与"服务没勾"（``240``）都要给出
   可分支的 ``reason``，而不是一句"加载失败"。
3. **失败也要缓存**：页面刷新会重放，一个坏 Key 或一对算不出路的坐标如果每次都
   重打，几小时就能把当天额度磨光。

**全程不联网**：``_geo.route_path`` 换成一个哑函数，``get_key`` 换成假 Key。
"""

from __future__ import annotations

import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import web_server
from agent_harness import Config
from agent_harness.tools import _baidu, _geo

#: 本地请求不能走系统代理（本机配了 HTTP 代理，走代理连不上 127.0.0.1）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_OK_PATH = [
    {"lat": 30.6598, "lng": 104.0633},
    {"lat": 30.6601, "lng": 104.0640},
    {"lat": 30.6620, "lng": 104.0660},
]


@pytest.fixture
def session() -> web_server.AgentSession:
    """一个 demo 会话：不连大模型、不写任何真实会话文件。"""
    return web_server.AgentSession(Config(api_key="test-key"), demo=True)


@pytest.fixture
def with_key(monkeypatch):
    """``_geo.has_any_key()`` 为真（但**不发真的请求**）。"""
    monkeypatch.setattr(_baidu, "get_key", lambda: "fake-server-ak")


def _fake_route(monkeypatch, payload: dict, counter: list[int] | None = None):
    """把门面的取折线换成哑函数，并记下被调了几次。"""

    def fake(mode, origin, destination, session=None):
        if counter is not None:
            counter.append(1)
        return payload, None

    monkeypatch.setattr(_geo, "route_path", fake)
    return fake


# ======================================================================
# 业务层（AgentSession.route_path）
# ======================================================================


def test_no_key_says_which_variable_to_fill(session):
    """没配 AK 时说清是哪一把，而不是"地图不可用"。"""
    result = session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    assert result["ok"] is False
    assert result["reason"] == "no_key"
    assert "BAIDU_MAP_AK" in result["error"]


def test_keys_that_cannot_draw_paths_are_still_no_key(session, monkeypatch):
    """只配了腾讯/高德 -> **仍报 ``no_key``**，不能报 ``network_error``。

    这两家没有折线能力（``_baidu.PATH_MODES`` 之外没人实现 ``route_path``）。
    2026-10-19 三家启用时空出来的一个坑：这里原来判 ``_geo.has_any_key()``，
    于是"只配了腾讯"会穿过闸门往下走，最后拿到的错误是一句网络失败 ——
    用户会去查网络、查 DNS，而真正要做的只是补一个百度 AK。
    """
    from agent_harness.tools import _amap, _tencent

    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-tencent")
    monkeypatch.setattr(_amap, "get_key", lambda: "fake-amap")

    result = session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    assert result["ok"] is False
    assert result["reason"] == "no_key", f"实际：{result}"
    assert "BAIDU_MAP_AK" in result["error"], "要指明补哪个变量"
    assert "折线" in result["error"], "要说清缺的是折线能力，不是地图"


def test_success_returns_points_and_source(session, with_key, monkeypatch):
    _fake_route(monkeypatch, {"status": 0, "result": {"path": _OK_PATH}})

    result = session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    assert result["ok"] is True
    assert result["mode"] == "driving"
    assert result["source"] == "baidu_lbs"
    assert result["points"] == _OK_PATH
    assert result["cached"] is False


def test_transit_is_refused_with_a_reason(session, with_key, monkeypatch):
    """公交只给距离与耗时，不画折线 —— 要明说，而不是给一条假的直线当路线。"""
    result = session.route_path("transit", "30.6598,104.0633", "30.6620,104.0660")
    assert result["ok"] is False
    assert result["reason"] == "unsupported"
    assert "公交" in result["error"]


def test_quota_error_becomes_a_branchable_reason(session, with_key, monkeypatch):
    """``302`` 必须报成 ``quota_exhausted``：前端据此提示"次日 0 点重置/充值"，
    而不是让用户去查网络。"""
    _fake_route(monkeypatch, {"status": 302, "message": "天配额超限"})

    result = session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    assert result["ok"] is False
    assert result["reason"] == "quota_exhausted"
    assert result["error"], "必须带一句人话"


def test_missing_service_becomes_config_error(session, with_key, monkeypatch):
    """``240``（服务没勾）与 ``302``（额度）是两套排查动作，不能混。"""
    _fake_route(monkeypatch, {"status": 240, "message": "服务被禁用"})

    result = session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    assert result["reason"] == "config_error"


def test_success_without_steps_is_not_an_empty_map(session, with_key, monkeypatch):
    """接口成功但没几何（两地之间没有可驾车路线）：报 ``no_geometry``，别装成功。"""
    _fake_route(monkeypatch, {"status": 0, "result": {"path": []}})

    result = session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    assert result["ok"] is False
    assert result["reason"] == "no_geometry"


def test_network_failure_is_reported_as_such(session, with_key, monkeypatch):
    monkeypatch.setattr(
        _geo, "route_path", lambda *a, **k: (None, "baidu: connection reset")
    )
    result = session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    assert result["ok"] is False
    assert result["reason"] == "network_error"


def test_cache_hits_do_not_call_the_provider_again(session, with_key, monkeypatch):
    counter: list[int] = []
    _fake_route(monkeypatch, {"status": 0, "result": {"path": _OK_PATH}}, counter)

    first = session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    second = session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    assert first["cached"] is False
    assert second["cached"] is True
    assert len(counter) == 1, "第二次必须命中缓存，不能再打一遍地图接口"
    assert second["points"] == _OK_PATH


def test_failures_are_cached_too(session, with_key, monkeypatch):
    """**失败也缓存** —— 这条最容易被漏，而它正是磨额度的那一条。"""
    counter: list[int] = []
    _fake_route(monkeypatch, {"status": 302}, counter)

    first = session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    second = session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    assert first["reason"] == "quota_exhausted"
    assert second["cached"] is True
    assert len(counter) == 1


def test_cache_key_includes_mode(session, with_key, monkeypatch):
    """键里必须带 ``mode``：驾车与步行的折线形状一样，混了也看不出来。"""
    counter: list[int] = []
    _fake_route(monkeypatch, {"status": 0, "result": {"path": _OK_PATH}}, counter)

    session.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    session.route_path("walking", "30.6598,104.0633", "30.6620,104.0660")
    assert len(counter) == 2


# ======================================================================
# HTTP 层（真的起一个服务，只测路由与参数校验）
# ======================================================================


@pytest.fixture
def live_server(session):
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
        web_server.Handler.session = original


def _get(url: str):
    return _OPENER.open(url, timeout=5)


def test_http_route_endpoint_is_wired(live_server, with_key, monkeypatch):
    """路由没接上时这里会 404 —— 前端只会静默退回虚线，很难发现。"""
    _fake_route(monkeypatch, {"status": 0, "result": {"path": _OK_PATH}})
    url = f"{live_server}/api/route?mode=driving&from=30.6598,104.0633&to=30.6620,104.0660"
    with _get(url) as resp:
        payload = __import__("json").loads(resp.read().decode("utf-8"))
    assert payload["ok"] is True
    assert len(payload["points"]) == 3


@pytest.mark.parametrize(
    "query",
    [
        "from=104.0633,30.6598&to=30.6620,104.0660",   # 纬度位置放了经度（104 > 90）
        "from=30.6598&to=30.6620,104.0660",            # 少一个分量
        "from=abc,def&to=30.6620,104.0660",            # 不是数字
        "from=0,0&to=30.6620,104.0660",                # 没传进来 / 几内亚湾
        "to=30.6620,104.0660",                         # 缺 from
    ],
)
def test_http_route_rejects_bad_coordinates(live_server, query):
    """参数不对就 400，**不猜顺序、不静默纠正** —— 猜错一次就是几百公里的线。"""
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(f"{live_server}/api/route?{query}")
    assert excinfo.value.code == 400
