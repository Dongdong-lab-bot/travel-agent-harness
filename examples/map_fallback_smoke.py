"""W11：地图多源兜底链冒烟 —— **纯离线、不需要任何 Key、不需要网络**。

对应需求 FR-46。``_run`` 按 ``_geo.PROVIDERS`` 的顺序逐个试、第一个成功就返回。
这个脚本存在的理由：

「百度额度用尽就切腾讯、腾讯也不行就切高德」这条链**没法靠真事实验证** ——
得真把两家的额度烧完才能看见一次连切，而那次要等到明天才能重来。
所以把每种情况都做成注入的假响应，**按三家顺序**从头走到尾：

1. 百度正常 -> 后两家**一次请求都不发**（不白烧另外两份额度）；
2. 百度 302 -> 切腾讯，返回里必须出现 ``source: tencent_lbs`` 与 ``source_note``；
3. 百度 302 + 腾讯 121 -> 切到第三家高德；
4. 三家都失败 -> 错误里要能同时看到 302 / 121 / 10003（否则只会去查网络）；
5. 公交 -> 百度断了由腾讯接住；**高德跳过且不记 attempt**（它要城市编码，我们没有）；
6. 只配第三家 -> 工具照常可用（旧代码在"没配腾讯 Key"这一步就返回了）。

**注意：2026-11-25 起生产只走腾讯（``PROVIDERS = ("tencent",)``），
所以本脚本**显式把顺序钉成三家**再演练。这不是"为了跑绿而改配置"，而是分工变了：
- 生产那条链（单源腾讯）由 ``tests/test_geo_fallback.py`` 与
  ``tests/test_tencent.py`` 守；
- 本脚本守的是**机制本身**：切源判定、``attempts`` 留痕、``source_note``、
  "没有这个能力就跳过且不记 attempt" —— 这些代码一行没删，只是因为单源平时
  走不到。钉住三家才能把它们逐个走一遍。

（历史：2026-10-19 单源百度期间也是这么钉的；2026-10~11 三家启用时不钉。）

真的切换（打真网络）由 ``scripts/probe_map_key.py`` 负责，那一步需要真 Key。
本脚本**永不返回 77**：它不依赖任何外部条件。

退出码：0 全通过 / 1 有断言失败。
"""

from __future__ import annotations

import json

from _common import fail, ok, step, title

from agent_harness.tools import _amap, _baidu, _geo, _tencent
from agent_harness.tools.stay import find_stay

#: 演练用顺序（**生产是单源腾讯**，见文档头）。只在"第 0 步"校验它已经生效。
DRILL_PROVIDERS = ("baidu", "tencent", "amap")
_geo.PROVIDERS = DRILL_PROVIDERS

# ----------------------------------------------------------------------
# 假对象（与离线用例同构，但这里是"演示给自己看"的）
# ----------------------------------------------------------------------


class FakeResponse:
    def __init__(self, payload: object = None, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


class FakeSession:
    """按 url 片段返回预置响应，并记录调用（用来证明"没打某一家"）。"""

    def __init__(self, name: str, routes: list[tuple[str, object]]):
        self.name = name
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url: str, params: dict | None = None, timeout=None):
        self.calls.append(url)
        for fragment, payload in self.routes:
            if fragment in url:
                return FakeResponse(payload)
        raise AssertionError(f"[{self.name}] 未预置该 url 的响应: {url}")


#: 百度正常的地理编码（``status`` 是**整数**，这一点与腾讯不同）
BAIDU_OK = {
    "status": 0,
    "result": {
        "location": {"lng": 104.0632, "lat": 30.6691},
        "precise": 1,
        "confidence": 70,
        "level": "门牌号",
    },
}
#: 百度"天配额超限"。注意百度 ``301`` 与腾讯 ``301`` 含义完全不同，所以文案要分表。
BAIDU_302 = {"status": 302, "message": "天配额超限"}
BAIDU_DRIVING_OK = {
    "status": 0,
    "result": {"routes": [{"distance": 10123, "duration": 2400}]},
}

TENCENT_OK = {
    "status": 0,
    "result": {
        "title": "宽窄巷子",
        "address": "青羊区",
        "location": {"lat": 30.6691, "lng": 104.0632},
    },
}
TENCENT_121 = {"status": 121, "message": "此 Key 每日调用量已达上限"}
TENCENT_DRIVING_OK = {
    "status": 0,
    "result": {"routes": [{"distance": 5200, "duration": 1800}]},
}
#: 公交响应（真实形状的简化版）。**公交和驾车不能用同一份假数据**：
#: 换乘链在 ``routes[].steps[].lines[]`` 里，驾车响应压根没有 ``steps``，
#: 拿它冒充公交会得到"有距离耗时、说不出坐哪路"——2026-11-02 之前正是这样。
TENCENT_TRANSIT_OK = {
    "status": 0,
    "result": {
        "routes": [
            {
                "distance": 4200,
                "duration": 45,
                "price": 300,
                "steps": [
                    {"mode": "WALKING", "distance": 458, "duration": 7, "direction": "南"},
                    {
                        "mode": "TRANSIT",
                        "lines": [
                            {
                                "vehicle": "BUS",
                                "title": "53路",
                                "station_count": 3,
                                "duration": 30,
                                "geton": {"title": "太升南路"},
                                "getoff": {"title": "小南街南"},
                            }
                        ],
                    },
                    {"mode": "WALKING", "distance": 455, "duration": 7, "direction": "西"},
                ],
            }
        ]
    },
}

AMAP_OK = {
    "status": "1",
    "infocode": "10000",
    "geocodes": [{"formatted_address": "成都宽窄巷子", "location": "104.0632,30.6691"}],
}
AMAP_10003 = {"status": "0", "info": "DAILY_QUERY_OVER_LIMIT", "infocode": "10003"}
AMAP_HOTELS = {
    "status": "1",
    "infocode": "10000",
    "count": "1",
    "pois": [
        {
            "name": "成都演示酒店",
            "address": "某路 1 号",
            "location": "104.0812,30.6523",
            "type": "住宿服务;宾馆酒店",
            "adname": "锦江区",
        }
    ],
}

failures: list[str] = []


def check(condition: bool, message: str) -> None:
    if condition:
        print(f"  [ok]   {message}")
    else:
        print(f"  [FAIL] {message}")
        failures.append(message)


def _wire(
    baidu_routes: list[tuple[str, object]],
    tencent_routes: list[tuple[str, object]],
    amap_routes: list[tuple[str, object]],
):
    """三家各给一个假 Session，并重置熔断表。

    熔断是**进程内按 URL 分池**的：不重置的话上一段的 302 会让下一段直接拿到
    ``breaker_open``、连假 Session 都不碰 —— 那种红看起来像"切换逻辑坏了"。
    """
    _baidu.reset_quota_state()
    _tencent.reset_quota_state()
    _amap.reset_quota_state()
    baidu = FakeSession("baidu", baidu_routes)
    tencent = FakeSession("tencent", tencent_routes)
    amap = FakeSession("amap", amap_routes)
    _baidu.build_session = lambda: baidu  # type: ignore[assignment]
    _tencent.build_session = lambda: tencent  # type: ignore[assignment]
    _amap.build_session = lambda: amap  # type: ignore[assignment]
    _baidu.get_key = lambda: "fake-baidu-ak"  # type: ignore[assignment]
    _tencent.get_map_key = lambda: "fake-tencent"  # type: ignore[assignment]
    _amap.get_key = lambda: "fake-amap"  # type: ignore[assignment]
    return baidu, tencent, amap


def case_order() -> None:
    _wire([], [], [])
    step("0) 演练顺序已钉成三家；生产是单源腾讯（两件事分开说）")
    check(
        _geo.PROVIDERS == DRILL_PROVIDERS,
        f"演练顺序 = {_geo.PROVIDERS}（期望 {' '.join(DRILL_PROVIDERS)}）",
    )
    check(_geo.has_any_key() is True, "三家都配了假 Key，地图整体可用")


def case_baidu_ok() -> None:
    step("1) 百度正常：数据来自百度，腾讯与高德一次都不该被请求")
    baidu, tencent, amap = _wire([("geocoding/v3", BAIDU_OK)], [], [])
    payload, error = _geo.geocode("成都宽窄巷子")
    check(error is None, "没有报错")
    check(bool(payload) and _geo.source_name(payload) == "baidu_lbs", "source = baidu_lbs")
    check(not _geo.source_extra(payload or {}), "没有 source_note（压根没切换）")
    check(len(baidu.calls) == 1, "百度发起了 1 次请求")
    check(tencent.calls == [], "腾讯 0 次请求 —— 不白烧第二份额度")
    check(amap.calls == [], "高德 0 次请求")


def case_switch_to_tencent() -> None:
    step("2) 百度 302：切腾讯，并且**必须**在返回里留痕")
    baidu, tencent, amap = _wire(
        [("geocoding/v3", BAIDU_302)], [("geocoder/v1", TENCENT_OK)], []
    )
    payload, error = _geo.geocode("成都宽窄巷子")
    check(error is None, "切换后整体成功（不是把 302 抛给用户）")
    check(bool(payload) and _geo.source_name(payload) == "tencent_lbs", "source = tencent_lbs")
    note = _geo.source_extra(payload or {}).get("source_note", "")
    check("302" in note and "百度" in note, f"source_note 里写明百度侧原因：{note}")
    attempts = (payload or {}).get("_attempts") or []
    check(
        attempts[:1]
        == [
            {
                "provider": "baidu",
                "outcome": "quota_exhausted",
                "detail": "geocoding/v3",
                "status": 302,
            }
        ],
        "attempts 第一条是百度 quota_exhausted",
    )
    check(len(tencent.calls) == 1, "腾讯真的被调用了 1 次")
    check(amap.calls == [], "高德 0 次请求 —— 第二家接住了就不用再往下")


def case_switch_to_amap() -> None:
    step("3) 百度 302 + 腾讯 121：切到第三家高德")
    baidu, tencent, amap = _wire(
        [("geocoding/v3", BAIDU_302)],
        [("geocoder/v1", TENCENT_121)],
        [("geocode/geo", AMAP_OK)],
    )
    payload, error = _geo.geocode("成都宽窄巷子")
    check(error is None, "连切两家之后整体成功")
    check(bool(payload) and _geo.source_name(payload) == "amap_lbs", "source = amap_lbs")
    attempts = (payload or {}).get("_attempts") or []
    check(
        [item.get("provider") for item in attempts] == ["baidu", "tencent"],
        f"attempts 记了前两家：{[item.get('provider') for item in attempts]}",
    )
    note = _geo.source_extra(payload or {}).get("source_note", "")
    check("302" in note, f"source_note 讲的是第一家（百度）的原因：{note}")
    check(len(amap.calls) == 1, "高德被调用了 1 次")


def case_all_failed() -> None:
    step("4) 三家都失败：错误里要同时看到三家的原因")
    _wire(
        [("place/v2/search", BAIDU_302)],
        [("place/v1/search", TENCENT_121)],
        [("place/text", AMAP_10003)],
    )
    payload, error = _geo.poi_search("酒店", "region(成都,0)")
    check(error is None and payload is not None, "拿到一条失败 payload（不是 None）")
    extra = _geo.error_extra(payload or {})
    check(
        extra.get("providers") == ["baidu", "tencent", "amap"],
        f"providers = {extra.get('providers')}（三家都要在，缺一家就说明有人被静默跳过了）",
    )
    statuses = [item.get("status") for item in extra.get("attempts", [])]
    check(statuses == [302, 121, 10003], f"三家状态都带上了：{statuses}")
    message, hint = _geo.check_status(payload)
    check("302" in message, f"错误短语里有百度的码：{message}")
    check(
        "备用源也失败" in hint and "121" in hint and "10003" in hint,
        "hint 里点明另外两家也失败了",
    )


def case_transit() -> None:
    step("5) 公交：百度断了由腾讯接住；高德**跳过且不记 attempt**")
    baidu, tencent, amap = _wire(
        [("directionlite/v1/transit", BAIDU_302)],
        [("direction/v1/transit", TENCENT_TRANSIT_OK)],
        [],
    )
    payload, _error = _geo.route("transit", "30.669,104.063", "30.652,104.081")
    check(bool(payload) and _geo.source_name(payload) == "tencent_lbs", "公交由腾讯接住")
    check(amap.calls == [], "高德 0 次请求 —— 它要城市编码，我们没有")
    routes = ((payload or {}).get("result") or {}).get("routes") or []
    segments = (routes[0].get("segments") if routes else []) or []
    rides = [s for s in segments if s.get("kind") == "ride"]
    check(
        bool(rides) and rides[0].get("line") == "53路",
        f"换乘链里有线路名：{[s.get('line') for s in rides]}",
    )
    check(
        rides[0].get("from_stop") == "太升南路" and rides[0].get("to_stop") == "小南街南",
        "上下车站点取自 lines[].geton/getoff（不在 steps 上）",
    )
    providers = [item.get("provider") for item in (payload or {}).get("_attempts") or []]
    check(
        providers == ["baidu"],
        f"attempts 只有百度：{providers}（'没有这个能力'不等于'试过并失败'）",
    )
    check(_geo.transit_available() is True, "transit_available() 仍为 True（腾讯能接）")


def case_only_amap() -> None:
    step("6) 只配第三家：工具照常可用（旧闸判的是 TENCENT_MAP_KEY，会直接返回）")
    _wire([], [], [("place/text", AMAP_HOTELS)])
    _baidu.get_key = lambda: ""  # type: ignore[assignment]
    _tencent.get_map_key = lambda: ""  # type: ignore[assignment]
    data = json.loads(find_stay("成都"))
    check(data.get("source") == "amap_lbs", "find_stay 的 source = amap_lbs")
    check(data.get("count") == 1, "拿到 1 家候选")
    check("source_note" in data, "带 source_note，说明为什么走的是高德")


def main() -> int:
    title("地图多源兜底链演练（百度 -> 腾讯 -> 高德，演练顺序）—— 纯离线")

    print(f"提示：演练把 PROVIDERS 钉成 {_geo.PROVIDERS}；生产是单源腾讯。")
    case_order()
    case_baidu_ok()
    case_switch_to_tencent()
    case_switch_to_amap()
    case_all_failed()
    case_transit()
    case_only_amap()

    print()
    if failures:
        fail(f"{len(failures)} 项不符：{failures}")
        return 1
    ok("7 段全部通过：顺序生效、不白烧额度、两级切换、三失败、公交跳过、只配第三家可用")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
