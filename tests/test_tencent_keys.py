"""多把腾讯 Key 的离线用例 —— 守"按 (Key, 接口) 熔断 + 当场换下一把"。

## 为什么值得单独一个文件

额度是 **``(Key, 接口)`` 二维**的。2026-11-25 实测：备用 Key 的 ``place``
还能命中 636 条，同一把 Key 的 ``geocoder`` 已经报 121。如果按"这把 Key 废了
就整把换掉"来做，那把 Key 剩下的 ``place``（最紧的井，200/日）就白扔了。

所以熔断表记的是 ``"<第几把>|<url>"``，不是 ``url`` 一张一维表。

## 七条约定，每条都有用例

1. **序号就是 .env 位次**：``#3`` 能直接对到 ``TENCENT_MAP_KEY_3``；
2. **中间空一个不丢后面的**：``_2`` 没填、``_3`` 填了，``_3`` 必须读得到；
3. **重复 Key 只算一次**：否则"换下一把"会拿同一把重试，还**不报错**；
4. **第一把撞 121 就当场用第二把补上这个请求** —— 用户不该因此丢一段路线；
5. **熔断是二维的**：``#2`` 的 ``place`` 废了，``#2`` 的 ``geocoder`` 照样能用；
6. **120（每秒限流）绝不熔断**：歇一下就能继续，熔一整天等于自己废半天额度；
7. **全部 Key 都废才认输**：``is_exhausted()`` 问的是"全军覆没"，门面靠它
   决定跳不跳过腾讯 —— 早一步返回 False 划算，早一步返回 True 就少一把可用。

**全程不联网**：假 Key + 假 Session。``get_map_key`` / ``_extra_map_keys``
两个关闸点由本文件的夹具显式设置（``conftest`` 默认把它们都摘空）。
"""

from __future__ import annotations

import pytest

from agent_harness.tools import _quota, _tencent


class FakeResponse:
    def __init__(self, payload: object = None, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


class KeyedSession:
    """按 ``params["key"]`` 返回不同响应的假 Session，并记录每次请求。

    ``by_key`` 的值可以是 dict（正常 JSON），也可以是 ``"HTTP 500"`` 这类
    字符串 —— 那表示"让 ``get_json`` 走 HTTP 非 2xx 的分支"。
    """

    def __init__(self, by_key: dict[str, object]):
        self.by_key = by_key
        self.calls: list[dict] = []

    def get(self, url: str, params: dict | None = None, timeout: int | None = None, **kw):
        key = (params or {}).get("key")
        self.calls.append({"url": url, "key": key})
        reply = self.by_key.get(key)
        if isinstance(reply, int):
            return FakeResponse(None, status_code=reply)
        return FakeResponse(reply)

    @property
    def keys_used(self) -> list[str]:
        return [call["key"] for call in self.calls]


OK = {"status": 0, "result": {"title": "宽窄巷子", "location": {"lat": 30.66, "lng": 104.05}}}
QUOTA = {"status": 121, "message": "此key每日调用量已达到上限"}
RATE_LIMITED = {"status": 120, "message": "此key每秒请求量已达上限"}


@pytest.fixture
def set_keys(monkeypatch):
    """把 Key 池设成给定的几把（位次从 1 开始，与 .env 命名一致）。"""

    def _apply(*keys: str) -> None:
        ordered = list(keys)
        primary = ordered[0] if ordered else ""
        extras = ordered[1:]
        monkeypatch.setattr(_tencent, "get_map_key", lambda: primary)
        monkeypatch.setattr(_tencent, "_extra_map_keys", lambda: extras)

    _tencent.reset_quota_state()
    yield _apply
    _tencent.reset_quota_state()


# ----------------------------------------------------------------------
# 一、Key 池的读取：顺序、位次、去重
# ----------------------------------------------------------------------


def test_keys_are_ordered_and_numbered_like_dotenv(set_keys):
    """``.env`` 里第几行就是第几号 —— 日志里的 ``#3`` 必须能对到 ``_3``。"""
    set_keys("K1", "K2", "K3")

    assert _tencent.get_map_keys() == [(1, "K1"), (2, "K2"), (3, "K3")]


def test_gap_in_the_middle_does_not_swallow_later_keys(set_keys):
    """``_2`` 没填、``_3`` 填了：``_3`` 仍要读到，且仍叫 ``#3`` 不是 ``#2``。"""
    set_keys("K1", "", "K3")

    assert _tencent.get_map_keys() == [(1, "K1"), (3, "K3")]


def test_duplicate_key_counted_once(set_keys):
    """同一把 Key 写两次只算一次（否则"换下一把"就是拿同一把重试）。"""
    set_keys("K1", "K1", "K3")

    assert _tencent.get_map_keys() == [(1, "K1"), (3, "K3")]


def test_secondary_key_alone_still_works(set_keys):
    """主 Key 空、只有 ``_2``：序号仍是 2，不会被挪成 1（避免日志对不上 .env）。"""
    set_keys("", "K2")

    assert _tencent.get_map_keys() == [(2, "K2")]
    assert _tencent.get_map_key() == ""


def test_no_keys_returns_empty(set_keys):
    set_keys()
    assert _tencent.get_map_keys() == []


# ----------------------------------------------------------------------
# 二、换 Key：第一把到额度就用下一把补上这个请求
# ----------------------------------------------------------------------


def test_first_key_quota_exhausted_falls_through_to_second(set_keys):
    """``#1`` 报 121 → 当场用 ``#2`` 把这次请求补上，调用方拿到的是正常结果。"""
    set_keys("K1", "K2")
    session = KeyedSession({"K1": QUOTA, "K2": OK})

    payload, error = _tencent.geocode("宽窄巷子", session)

    assert error is None
    assert payload["status"] == 0
    assert session.keys_used == ["K1", "K2"]


def test_exhausted_key_is_never_retried_today(set_keys):
    """``#1`` 熔断之后不再发请求 —— 第二次只打 ``#2`` 一次。"""
    set_keys("K1", "K2")
    session = KeyedSession({"K1": QUOTA, "K2": OK})

    _tencent.geocode("宽窄巷子", session)
    session.calls.clear()
    _tencent.geocode("锦里", session)

    assert session.keys_used == ["K2"]


def test_all_keys_exhausted_returns_121_payload_first_time(set_keys):
    """三把全是 121：**第一次**要把 121 原文交回去（排查文案比"已熔断"有用）。"""
    set_keys("K1", "K2", "K3")
    session = KeyedSession({"K1": QUOTA, "K2": QUOTA, "K3": QUOTA})

    payload, error = _tencent.geocode("宽窄巷子", session)

    assert error is None
    assert payload["status"] == 121
    assert session.keys_used == ["K1", "K2", "K3"]


def test_all_keys_exhausted_then_stops_requesting(set_keys):
    """全废之后的下一次调用**一个请求都不发**，且错误能被门面认成熔断。"""
    set_keys("K1", "K2")
    session = KeyedSession({"K1": QUOTA, "K2": QUOTA})
    _tencent.geocode("宽窄巷子", session)
    session.calls.clear()

    payload, error = _tencent.geocode("锦里", session)

    assert session.calls == []
    assert payload is None
    assert _quota.is_exhausted_error(error)


# ----------------------------------------------------------------------
# 三、二维熔断：一把 Key 的某个接口废了，不牵连别的
# ----------------------------------------------------------------------


def test_breaker_is_per_key_and_per_endpoint(set_keys):
    """``#1`` 的 geocode 废了，``#1`` 的 place 仍该被用到。

    这条是"不能整把换 Key"的核心证据 —— 少一半额度就是这么丢的。
    """
    set_keys("K1", "K2")
    geocode_session = KeyedSession({"K1": QUOTA, "K2": OK})
    _tencent.geocode("宽窄巷子", geocode_session)

    place_session = KeyedSession({"K1": OK, "K2": OK})
    _tencent.poi_search("故宫", "region(北京,0)", session=place_session)

    assert place_session.keys_used == ["K1"]


def test_is_exhausted_means_all_keys_dead(set_keys):
    """门面问"要不要跳过腾讯"：一把废了不算，全废才算。"""
    set_keys("K1", "K2")
    url = _tencent.GEOCODER_URL

    _tencent._mark_exhausted(1, url)
    assert _tencent.is_exhausted(url) is False

    _tencent._mark_exhausted(2, url)
    assert _tencent.is_exhausted(url) is True


def test_is_exhausted_false_when_no_key_configured(set_keys):
    """没配 Key 不是"熔断" —— 两种情况的提示文案不同，不能混。"""
    set_keys()
    assert _tencent.is_exhausted(_tencent.GEOCODER_URL) is False


def test_quota_snapshot_uses_slot_names_and_never_leaks_keys(set_keys):
    """快照里的键是 ``"2|url"``，**不含 Key 本身** —— 这张表会被打印出来。"""
    set_keys("SECRET-K1", "SECRET-K2")
    _tencent._mark_exhausted(2, _tencent.GEOCODER_URL)

    snapshot = _tencent.quota_snapshot()

    assert list(snapshot) == [f"2|{_tencent.GEOCODER_URL}"]
    assert "SECRET" not in str(snapshot)


# ----------------------------------------------------------------------
# 四、两个不该换 Key 的情形
# ----------------------------------------------------------------------


def test_rate_limit_120_is_not_exhaustion(set_keys):
    """120 是每秒限流：不熔断、不换 Key、交回原文让上层报"稍后再试"。"""
    set_keys("K1", "K2")
    session = KeyedSession({"K1": RATE_LIMITED, "K2": OK})

    payload, error = _tencent.geocode("宽窄巷子", session)

    assert error is None
    assert payload["status"] == 120
    assert session.keys_used == ["K1"]
    assert _tencent.quota_snapshot() == {}
    assert _tencent.is_exhausted(_tencent.GEOCODER_URL) is False


def test_network_error_does_not_rotate_to_next_key(set_keys):
    """HTTP 500 换一把也是同一条网线：只打一次就返回，别把超时叠三倍。"""
    set_keys("K1", "K2", "K3")
    session = KeyedSession({"K1": 500, "K2": OK, "K3": OK})

    payload, error = _tencent.geocode("宽窄巷子", session)

    assert payload is None
    assert error == "HTTP 500"
    assert session.keys_used == ["K1"]


def test_no_key_configured_reports_config_error(set_keys):
    set_keys()
    session = KeyedSession({})

    payload, error = _tencent.geocode("宽窄巷子", session)

    assert payload is None
    assert "no TENCENT_MAP_KEY configured" in error
    assert session.calls == []
