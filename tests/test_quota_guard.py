"""当日额度熔断（省配额的第一道闸）。

## 为什么要有这个

腾讯的额度**按接口分池**：``place/v1/search`` 个人开发者只有 200 次/日，
``geocoder/v1`` / ``direction/v1`` 是 6000 次/日。额度用尽后接口一直返回
``status=121``，但**原来的代码会一遍遍重试** —— 一次三日游解析 9 个地名就是
9 次无效请求：慢、日志脏、看起来像"服务挂了"。用户实测过"测试时配额很快用完"
（2026-10-18）。

## 这里的四条行为（都是刻意的）

1. 同一个接口报过 121 -> 今天不再发请求；
2. **只按 URL 分池**：place 用尽不影响 geocoder（否则 ``/api/geocode`` 的兜底就废了）；
3. 日期一变自动失效（次日 0 点重置，不落盘、不做永久黑名单）；
4. 只有 121 熔断。120（每秒频率）歇一下就能继续，不该封一整天。

这些断言都用假 session，不联网。
"""

from __future__ import annotations

import pytest

from agent_harness.tools import _tencent


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


class _FakeSession:
    """记录每个 URL 被调了几次；永远返回同一份 payload。"""

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[str] = []

    def get(self, url, params=None, timeout=None):  # noqa: ANN001, ANN201
        self.calls.append(url)
        return _FakeResponse(self.payload)


@pytest.fixture
def fake_key(monkeypatch):
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-key")
    _tencent.reset_quota_state()
    yield
    _tencent.reset_quota_state()


def test_quota_exhaustion_stops_further_calls(fake_key, monkeypatch) -> None:
    """121 之后同一接口不再发请求 —— 这是省配额的核心。"""
    session = _FakeSession({"status": 121, "message": "daily limit"})
    monkeypatch.setattr(_tencent, "build_session", lambda: session)

    first, err1 = _tencent.poi_search("酒店", "region(成都,0)")
    assert err1 is None and first["status"] == 121  # 第一次照实返回给上层
    assert len(session.calls) == 1

    second, err2 = _tencent.poi_search("酒店", "region(成都,0)")
    assert second is None
    assert "exhausted" in (err2 or "")
    assert len(session.calls) == 1, "熔断后不该再发请求"


def test_exhaustion_is_per_endpoint(fake_key, monkeypatch) -> None:
    """place 用尽**不影响** geocoder —— 否则 `/api/geocode` 的兜底就废了。"""
    session = _FakeSession({"status": 121, "message": "daily limit"})
    monkeypatch.setattr(_tencent, "build_session", lambda: session)

    _tencent.poi_search("酒店", "region(成都,0)")
    _tencent.geocode("成都宽窄巷子")

    # 两个不同的接口各打了一次（说明 geocoder 没被 place 的熔断连坐）
    assert len(session.calls) == 2
    assert session.calls[0] != session.calls[1]


def test_exhaustion_expires_next_day(fake_key, monkeypatch) -> None:
    """跨自然日自动失效：不落盘、不做永久黑名单。"""
    session = _FakeSession({"status": 121, "message": "daily limit"})
    monkeypatch.setattr(_tencent, "build_session", lambda: session)

    _tencent.poi_search("酒店", "region(成都,0)")
    assert len(session.calls) == 1
    # 同一天再调：熔断已生效，不该再发（这一步不能省 ——
    # 少了它，"换天恢复"这条断言在熔断根本没实现时也会通过，等于白写）
    _tencent.poi_search("酒店", "region(成都,0)")
    assert len(session.calls) == 1

    monkeypatch.setattr(_tencent, "_today", lambda: "2099-01-01")
    _tencent.poi_search("酒店", "region(成都,0)")
    assert len(session.calls) == 2, "换了一天就应该重新允许尝试"


def test_other_errors_do_not_trip_the_breaker(fake_key, monkeypatch) -> None:
    """只有 121 熔断。113（没授权）/300（参数错）这类改了配置就能好，不该封一天。"""
    session = _FakeSession({"status": 113, "message": "not authorized"})
    monkeypatch.setattr(_tencent, "build_session", lambda: session)

    _tencent.poi_search("酒店", "region(成都,0)")
    _tencent.poi_search("酒店", "region(成都,0)")
    assert len(session.calls) == 2
    assert _tencent.quota_snapshot() == {}


def test_snapshot_lists_exhausted_endpoints(fake_key, monkeypatch) -> None:
    """体检/调试要能一眼看到"今天哪个接口被判定用尽了"。"""
    session = _FakeSession({"status": 121, "message": "daily limit"})
    monkeypatch.setattr(_tencent, "build_session", lambda: session)

    _tencent.poi_search("酒店", "region(成都,0)")
    snapshot = _tencent.quota_snapshot()
    assert len(snapshot) == 1
    assert "place" in next(iter(snapshot))
