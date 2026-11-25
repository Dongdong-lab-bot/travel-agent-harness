"""百度地图 provider 的离线用例（**当前生产路径**）。

这个文件回答三个问题，每个都对应一类真实故障：

1. **归一化对不对**：百度 ``results`` / ``name`` / ``telephone`` 有没有正确变成
   腾讯形状的 ``data`` / ``title`` / ``tel``。错了不会抛异常，只会让酒店卡片变空白。
2. **错误码分得对不对**：``4`` / ``301`` / ``302`` 是额度，``401/402`` 是并发，
   ``210`` 是 IP 白名单，``240`` 是没勾服务。分错会把"额度用尽"讲成"配置有问题"，
   排查方向全错。
3. **它在多源链里排第几**：本文件把顺序钉成 ``("baidu", "tencent", "amap")``
   再测（生产 2026-11-25 起只走腾讯）。百度**没有删**，随时能加回第一位；
   但"生产走哪几家"由 ``test_geo_fallback.py`` 读源码守着，不在这里断言。

**全程不联网、不需要 Key**：``build_session`` 换成假 Session，``get_key`` 换成假 Key。
"""

from __future__ import annotations

import json

import pytest

from agent_harness.tools import _amap, _baidu, _geo, _tencent
from agent_harness.tools import map as map_tools
from agent_harness.tools import stay as stay_tools

# ----------------------------------------------------------------------
# 假 Session：按 url 片段路由
# ----------------------------------------------------------------------


class FakeResponse:
    def __init__(self, payload: object = None, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class FakeSession:
    def __init__(self, routes: list[tuple[str, object]]):
        self.routes = routes
        self.calls: list[dict] = []

    def get(self, url: str, params: dict | None = None, timeout=None, headers=None):
        self.calls.append({"url": url, "params": dict(params or {})})
        for fragment, behavior in self.routes:
            if fragment in url:
                if isinstance(behavior, Exception):
                    raise behavior
                if isinstance(behavior, FakeResponse):
                    return behavior
                return FakeResponse(behavior)
        raise AssertionError(f"未预置该 url 的响应: {url}")


#: 本文件测的是"百度 provider 在多源链里的行为"，不是"生产走哪几家"。
#: 2026-11-25 起生产只走腾讯，百度退成可回滚项（实现一行没删），
#: 所以这里把顺序显式钉回三家 —— 与 ``examples/map_fallback_smoke.py`` 同一手法：
#: 生产配置由 ``test_geo_fallback.py`` 里读源码那条守着，两件事分开。
BAIDU_CHAIN = ("baidu", "tencent", "amap")


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """假 AK + 清熔断表 + 钉住多源顺序。真 AK 在 .env 里，绝不能让用例打到真接口。"""
    monkeypatch.setattr(_geo, "PROVIDERS", BAIDU_CHAIN)
    monkeypatch.setattr(_baidu, "get_key", lambda: "fake-baidu-ak")
    monkeypatch.setattr(_baidu, "get_js_key", lambda: "fake-js-ak")
    _baidu.reset_quota_state()
    yield
    _baidu.reset_quota_state()


def _patch(monkeypatch, routes: list[tuple[str, object]]) -> FakeSession:
    session = FakeSession(routes)
    monkeypatch.setattr(_baidu, "build_session", lambda: session)
    return session


# ----------------------------------------------------------------------
# 样本：**百度原始形状**（不是归一后的），这样才测得到归一化
# ----------------------------------------------------------------------

GEOCODE_OK = {
    "status": 0,
    "result": {
        "location": {"lng": 104.0632, "lat": 30.6691},
        "precise": 1,
        "confidence": 70,
        "comprehension": 100,
        "level": "门牌号",
    },
}

PLACE_OK = {
    "status": 0,
    "message": "ok",
    "results": [
        {
            "name": "成都宽窄巷子亚朵酒店",
            "location": {"lat": 30.6695, "lng": 104.0551},
            "address": "成都市青羊区长顺上街",
            "province": "四川省",
            "city": "成都市",
            "area": "青羊区",
            "telephone": "028-88886666",
            "detail_info": {"tag": "经济型酒店", "type": "酒店"},
        },
        {
            # 没有坐标：必须被丢掉，喂给前端会直接崩
            "name": "某家没有坐标的店",
            "location": {},
            "address": "成都市",
            "city": "成都市",
            "area": "青羊区",
        },
    ],
    "total": 2,
}

DRIVING_OK = {
    "status": 0,
    "result": {
        "routes": [
            {"distance": 10123, "duration": 2400},
            {"distance": 12084, "duration": 1860},
        ]
    },
}


# ----------------------------------------------------------------------
# 一、生产配置
# ----------------------------------------------------------------------


def test_local_chain_pins_baidu_first():
    """本文件把多源顺序钉成百度优先 —— **是为了测百度的归一化**，不是生产配置。

    ``_run`` 按元组顺序逐个试、第一个成功就返回，所以钉住顺序才能让"百度成功 /
    百度额度用尽切腾讯 / 两家都挂"这三种分支各走一遍。生产是单源腾讯
    （2026-11-25 起），那条事实由 ``test_geo_fallback.py`` 读 ``_geo.py`` 源码守着。
    """
    assert _geo.PROVIDERS == BAIDU_CHAIN
    assert _geo.PROVIDERS[0] == "baidu"


def test_available_lists_every_provider_even_without_key():
    """体检表要**一家不漏**地列出来（False 也要在），否则"没配的那家"看不见。

    本文件的夹具只配了百度，所以这里是 ``{"baidu": True, 另两家 False}`` ——
    形状比具体值更重要：加回一家时这张表必须自己长出新键，不能靠人记得去改。
    """
    assert _geo.available() == {"baidu": True, "tencent": False, "amap": False}


def test_map_is_usable_when_only_the_second_provider_has_a_key(monkeypatch):
    """只配了腾讯也算法"地图可用" —— 判据不能写死 ``_baidu.get_key()``。

    "用户明明填了 Key，却拿到一句'没配 Key'" 是这批 bug 里最难自证的一种：
    报错指向配置，而配置是对的，于是人会去重装依赖。
    """
    monkeypatch.setattr(_baidu, "get_key", lambda: "")
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-tencent")
    assert _geo.has_any_key() is True


def test_transit_is_available_with_only_baidu():
    """公交的判据是"任意一家既配了 Key 又能做公交"，不是"百度有没有 Key"。"""
    assert _geo.transit_available() is True


def test_path_available_only_counts_providers_that_can_draw(monkeypatch):
    """折线的可用性判据**比"地图可用"更窄**：会画 + 配了 Key。

    判据是"谁实现了 ``route_path``"，不是"谁排第一"。2026-11-25 给腾讯补上之后
    两家都会画，高德仍然不会 —— 所以"只配高德"时地图可用、折线不可用。
    这两个判断混成一个闸，``/api/route_path`` 就会把"没有折线源"误诊成"网络失败"。
    """
    # 本文件夹具给的是假百度 AK
    assert _geo.has_any_key() is True
    assert _geo.path_available() is True

    # 只有腾讯：仍然能画（它也有 route_path，只是走 direction/v1 的压缩 polyline）
    monkeypatch.setattr(_baidu, "get_key", lambda: "")
    monkeypatch.setattr(_amap, "get_key", lambda: "")
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "fake-tencent")
    assert _geo.has_any_key() is True
    assert _geo.path_available() is True, "腾讯实现了 route_path，不能当成没有"

    # 只剩高德：地图整体可用，但没人画得出折线
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "")
    monkeypatch.setattr(_amap, "get_key", lambda: "fake-amap")
    assert _geo.has_any_key() is True
    assert _geo.path_available() is False, "高德没有 route_path，不能算可用"


# ----------------------------------------------------------------------
# 〇、BD-09 <-> GCJ-02：**唯一的换乘站**
# ----------------------------------------------------------------------


def _meters(a: tuple[float, float], b: tuple[float, float]) -> float:
    """两点球面距离（米）。只给用例用，不做投影。"""
    import math

    (lat1, lng1), (lat2, lng2) = a, b
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def test_the_offset_is_real_and_about_a_kilometre():
    """BD-09 与 GCJ-02 在深圳这一带差 700-900 m —— 这就是"公园跑到海里"的量级。

    这条用例存在的意义：**别把换算当装饰**。少了这一步不会报错，只会整体偏移。
    """
    gcj = (22.522063, 113.947949)
    bd_lng, bd_lat = _baidu.gcj02_to_bd09(gcj[1], gcj[0])
    assert _meters(gcj, (bd_lat, bd_lng)) == pytest.approx(800, abs=180)
    # 方向固定：BD-09 一定在 GCJ-02 的东北侧（经度、纬度都更大）
    assert bd_lat > gcj[0] and bd_lng > gcj[1]


def test_round_trip_lands_within_a_meter():
    """换过去再换回来必须回到原点；偏移量的逆运算写反是很常见的错。"""
    for lat, lng in [(22.5375, 113.9733), (39.9163, 116.3972), (30.6598, 104.0633)]:
        bd_lng, bd_lat = _baidu.gcj02_to_bd09(lng, lat)
        back_lng, back_lat = _baidu.bd09_to_gcj02(bd_lng, bd_lat)
        assert _meters((lat, lng), (back_lat, back_lng)) < 1.0


def test_outside_china_is_left_alone():
    """公式只在国内成立；境外的点原样返回，不要凭空加偏移。"""
    assert _baidu.gcj02_to_bd09(139.7671, 35.6812) == (139.7671, 35.6812)
    assert _baidu.bd09_to_gcj02(139.7671, 35.6812) == (139.7671, 35.6812)


def test_route_pair_text_is_parsed_leniently():
    """``"纬度,经度"`` 解析不了就原样发出去 —— 让百度报参数错，别在这里猜一个点。"""
    assert _baidu._gcj_pair_to_bd_text("30.6,104.0").startswith("30.60")
    assert _baidu._gcj_pair_to_bd_text("乱写的") == "乱写的"
    assert _baidu._gcj_pair_to_bd_text(None) == ""
    assert _baidu._gcj_pair_to_bd_text("1,2,3") == "1,2,3"


def test_baidu_never_asks_for_gcj02_coordinates():
    """不许再回头去要 ``gcj02`` —— 百度不认，写回去等于把偏移再吃一遍。

    这条是给未来的人看的：文档里"传 ret_coordtype=gcj02 就能拿 GCJ-02"的说法
    曾经存在很久且看起来完全合理，只有拿已知地点往返验证才会发现它是假的。
    """
    import inspect

    source = inspect.getsource(_baidu)
    assert '"ret_coordtype": "gcj02"' not in source
    assert '"coord_type": "gcj02"' not in source
    assert '"bd09ll"' in source


# ----------------------------------------------------------------------
# 二、地理编码归一化
# ----------------------------------------------------------------------


def test_geocode_converts_bd09_back_to_gcj02(monkeypatch):
    """百度吐的是 BD-09（``ret_coordtype`` 对它无效），这一层必须换回 GCJ-02。

    反例值得记一笔：不换算时同一地点在图上偏约 900 m 东北。城市级别看不出来，
    贴到海岸线才露馅 ——"深圳湾公园"明明在绿道上，画出来却在海里 500 m。
    """
    session = _patch(monkeypatch, [("geocoding/v3", GEOCODE_OK)])
    payload, error = _baidu.geocode("成都宽窄巷子")
    assert error is None
    assert _baidu.check_status(payload) == ("", "")

    location = payload["result"]["location"]
    # 30.6691/104.0632 是百度给的 BD-09；换回 GCJ-02 应当是 30.6629/104.0568
    assert location["lat"] == pytest.approx(30.6629, abs=5e-4)
    assert location["lng"] == pytest.approx(104.0568, abs=5e-4)
    assert (location["lat"], location["lng"]) != (30.6691, 104.0632), "不许原样透传"
    # level / confidence 留着给模型看（"门牌号"比"城市"可信）
    assert payload["result"]["level"] == "门牌号"
    assert payload["result"]["confidence"] == 70

    params = session.calls[0]["params"]
    assert params["ak"] == "fake-baidu-ak"
    assert params["output"] == "json"
    # 明写 bd09：万一哪天百度真开始认这个开关，我们也还是对的
    assert params["ret_coordtype"] == "bd09ll"


def test_geocode_without_location_returns_empty_result(monkeypatch):
    """status=0 但没有坐标时不许编一个点 —— 交给上层报"定位失败"。"""
    _patch(monkeypatch, [("geocoding/v3", {"status": 0, "result": {}})])
    payload, error = _baidu.geocode("某个查不到的地方")
    assert error is None
    assert payload["result"] == {}


# ----------------------------------------------------------------------
# 三、POI 归一化（四处改名）
# ----------------------------------------------------------------------


def test_poi_renames_results_to_data(monkeypatch):
    _patch(monkeypatch, [("place/v2/search", PLACE_OK)])
    payload, error = _baidu.poi_search("酒店", "region(成都,0)")
    assert error is None

    items = payload["data"]
    # 两条里有一条没坐标，必须只剩一条
    assert len(items) == 1
    item = items[0]
    assert item["title"] == "成都宽窄巷子亚朵酒店"
    assert item["tel"] == "028-88886666"
    assert item["category"] == "经济型酒店"
    assert item["location"]["lat"] == pytest.approx(30.6632, abs=5e-4)
    assert item["location"]["lng"] == pytest.approx(104.0487, abs=5e-4)
    assert item["location"] != {"lat": 30.6695, "lng": 104.0551}, "BD-09 不许原样透传"
    assert item["ad_info"] == {"city": "成都市", "district": "青羊区"}
    assert payload["total"] == 2


def test_poi_translates_boundary_to_region(monkeypatch):
    """``region(成都,0)`` 是腾讯写法，百度只认城市名。"""
    session = _patch(monkeypatch, [("place/v2/search", PLACE_OK)])
    _baidu.poi_search("酒店", "region(成都,0)", page_size=5, page_index=2)

    params = session.calls[0]["params"]
    assert params["region"] == "成都"
    assert params["page_size"] == 5
    # 百度 page_num **从 0 开始**，调用方传的是 1-based
    assert params["page_num"] == 1
    assert params["scope"] == 2, "scope=2 才有 detail_info.tag（category 的来源）"
    assert params["ret_coordtype"] == "bd09ll"


def test_poi_rejects_empty_region():
    payload, error = _baidu.poi_search("酒店", "")
    assert payload is None
    assert "region" in error


def test_poi_page_size_is_clamped(monkeypatch):
    """百度硬限 20；超出会被服务端拒绝，所以本地先夹住。"""
    session = _patch(monkeypatch, [("place/v2/search", PLACE_OK)])
    _baidu.poi_search("酒店", "region(成都,0)", page_size=999)
    assert session.calls[0]["params"]["page_size"] == 20


# ----------------------------------------------------------------------
# 四、路线归一化（单位不许动）
# ----------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["driving", "walking", "transit"])
def test_route_converts_seconds_to_minutes(monkeypatch, mode):
    """百度 ``duration`` 是**秒**，上层 ``parse_route_payload`` 认的是**分钟**。

    这条是"不报错但给错数字"的守门人：不换算的话 2400 秒会变成"2400 分钟"
    （40 分钟的路讲成 40 小时），而 HTTP 与 status 全都是成功的。
    ``distance`` 两家都是米，不换算。
    """
    session = _patch(monkeypatch, [(f"directionlite/v1/{mode}", DRIVING_OK)])
    payload, error = _baidu.route(mode, "30.630,104.142", "30.669,104.058")
    assert error is None
    assert _baidu.check_status(payload) == ("", "")

    routes = payload["result"]["routes"]
    assert routes[0]["distance"] == 10123
    assert routes[0]["duration"] == 40, "2400 秒应当是 40 分钟"
    assert routes[1]["duration"] == 31, "1860 秒应当是 31 分钟"

    params = session.calls[0]["params"]
    # 入参先换成 BD-09，再明写 bd09 —— 两头对齐，谁也不用猜百度认不认这个开关
    assert params["coord_type"] == "bd09ll"
    assert params["ret_coordtype"] == "bd09ll"
    assert params["origin"] == "30.636189,104.148465"


def test_route_rejects_unknown_mode():
    payload, error = _baidu.route("flying", "30.6,104.0", "30.7,104.1")
    assert payload is None
    assert "unsupported mode" in error


# ----------------------------------------------------------------------
# 五、错误码分表
# ----------------------------------------------------------------------


@pytest.mark.parametrize("status", [4, 301, 302])
def test_quota_statuses_are_classified_and_break_the_circuit(monkeypatch, status):
    """``4`` / ``301`` / ``302`` 都是额度类 —— 命中后今天不再打这个接口。"""
    session = _patch(monkeypatch, [("geocoding/v3", {"status": status})])
    payload, _ = _baidu.geocode("成都")
    message, hint = _baidu.check_status(payload)
    assert f"status={status}" in message
    assert hint, "额度问题必须给出可执行的下一步"
    assert _baidu.is_exhausted(_baidu.GEOCODE_URL) is True

    # 第二次调用**不发请求**：calls 数量不变
    before = len(session.calls)
    _second, error = _baidu.geocode("成都")
    assert len(session.calls) == before
    assert error and "quota" in error


@pytest.mark.parametrize("status", [401, 402])
def test_concurrency_statuses_do_not_break_the_circuit(monkeypatch, status):
    """并发超限是**秒级**的：熔断会把它升级成"整天不可用"。"""
    _patch(monkeypatch, [("geocoding/v3", {"status": status})])
    _baidu.geocode("成都")
    assert _baidu.is_exhausted(_baidu.GEOCODE_URL) is False
    assert status in _geo._BAIDU_RATE_STATUS


@pytest.mark.parametrize("status", [210, 220, 240, 200, 5, 101])
def test_config_statuses_are_recognised(monkeypatch, status):
    """IP 白名单(210) / Referer(220) / 没勾服务(240) / AK 有误(200) 都要说清。"""
    _patch(monkeypatch, [("geocoding/v3", {"status": status})])
    payload, _ = _baidu.geocode("成都")
    message, hint = _baidu.check_status(payload)
    assert message
    assert hint and "未知错误码" not in hint
    assert status in _geo._BAIDU_CONFIG_STATUS


@pytest.mark.parametrize("status", [2, 8])
def test_param_statuses_are_not_config_errors(monkeypatch, status):
    """参数错是**我们自己的 bug**，不许被归成"Key 配错了"。"""
    _patch(monkeypatch, [("geocoding/v3", {"status": status})])
    payload, _ = _baidu.geocode("成都")
    _baidu.check_status(payload)
    assert status in _geo._BAIDU_PARAM_STATUS
    assert status not in _geo._BAIDU_CONFIG_STATUS


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (4, "quota_exhausted"),
        (301, "quota_exhausted"),
        (302, "quota_exhausted"),
        (401, "rate_limited"),
        (402, "rate_limited"),
        (210, "config_error"),
        (220, "config_error"),
        (240, "config_error"),
        (200, "config_error"),
        (2, "rejected"),
        (8, "rejected"),
        (1, "unexpected_response"),
    ],
)
def test_classify_baidu_statuses(status, expected):
    """归类结果决定"要不要换下一家"，也决定 ``attempts`` 里写什么。

    **这里测行为，不测常量**。只断言 ``status in _geo._BAIDU_QUOTA_STATUS``
    是同义反复 —— 把集合改坏它照样绿。2026-10-19 的违例演练正是这么发现
    "门面抄了一份错误码副本、却没有任何断言守着"这个问题的。
    """
    assert _geo._classify({"status": status}, "baidu") == expected


def test_missing_status_is_not_success():
    """没有 status 字段**不许**当成功 —— 结构变了要暴露。"""
    message, _hint = _baidu.check_status({"foo": "bar"})
    assert message
    message, _hint = _baidu.check_status({"status": 0, "result": {}})
    assert message == ""


# ----------------------------------------------------------------------
# 六、工具层端到端（只配百度，走真实门面）
# ----------------------------------------------------------------------


def test_plan_route_works_with_baidu_only(monkeypatch):
    """只配百度时 ``plan_route`` 要能出数，且 ``source`` 是 ``baidu_lbs``。"""
    _patch(
        monkeypatch,
        [
            ("geocoding/v3", GEOCODE_OK),
            ("directionlite/v1/driving", DRIVING_OK),
        ],
    )
    data = json.loads(map_tools.plan_route("30.630,104.142", "30.669,104.058", "driving"))
    assert data["distance_meters"] == 10123
    # 2400 秒 -> 40 分钟（换算发生在 parse_route_payload，不在 provider）
    assert data["duration_minutes"] == 40
    assert data["source"] == "baidu_lbs"


def test_find_stay_works_with_baidu_only(monkeypatch):
    """住宿候选走百度 POI，字段要能填进卡片（标题/坐标/地址）。"""
    _patch(monkeypatch, [("place/v2/search", PLACE_OK)])
    data = json.loads(stay_tools.find_stay("成都", max_results=3))
    assert data.get("stays"), f"应当有候选，实际: {data}"
    first = data["stays"][0]
    assert first["name"] == "成都宽窄巷子亚朵酒店"
    assert first["location"]["lat"] == pytest.approx(30.6632, abs=5e-4)
    assert data["source"] == "baidu_lbs"


def test_transit_route_works_with_baidu_only(monkeypatch):
    """公交单源也要能出数（高德不支持不是问题，百度支持）。"""
    _patch(monkeypatch, [("directionlite/v1/transit", DRIVING_OK)])
    data = json.loads(map_tools.plan_route("30.630,104.142", "30.669,104.058", "transit"))
    assert data["mode"] == "transit"
    assert data["distance_meters"] == 10123
    assert data["source"] == "baidu_lbs"


# ----------------------------------------------------------------------
# 六、折线（``steps[].path``）—— 只给网页画线，不进模型上下文
# ----------------------------------------------------------------------

#: 带折线的响应。``path`` 是 ``lng,lat;lng,lat``，**与入参 origin 的 lat,lng 相反**。
ROUTE_WITH_PATH = {
    "status": 0,
    "result": {
        "routes": [
            {
                "distance": 1200,
                "duration": 600,
                "steps": [
                    {"path": "104.063300,30.659800;104.064000,30.660100"},
                    {"path": "104.065000,30.661000;104.066000,30.662000"},
                ],
            }
        ]
    },
}


def test_parse_path_reads_lng_then_lat():
    """``path`` 的点序是 **(经度, 纬度)**，与入参 ``origin`` 的 (纬度, 经度) 相反。

    搞反了整条线会跑到几百公里外，而 ``status`` 依然是 0 —— 这是本项目里
    第三个"不报错但全错"的坐标陷阱（前两个是 ret_coordtype 漏传、BMapGL.Point 反序）。
    """
    points = _baidu.parse_path("104.0633,30.6598;104.0640,30.6601")
    assert points == [
        {"lat": 30.6598, "lng": 104.0633},
        {"lat": 30.6601, "lng": 104.0640},
    ]


def test_parse_path_skips_broken_points():
    """坏段跳过而不是抛异常：少一个点还能画，抛出去整张图就没了。"""
    points = _baidu.parse_path("104.06,30.65;;坏段;1,2,3;;104.07,30.66")
    assert len(points) == 2
    assert points[0]["lng"] == 104.06
    assert points[-1]["lng"] == 104.07
    assert _baidu.parse_path("") == []
    assert _baidu.parse_path(None) == []


def test_downsample_keeps_first_and_last():
    """抽稀必须保留首尾 —— 首尾各缩进一格，看着像"没到终点"。"""
    points = [{"lat": 30.0 + i * 0.001, "lng": 104.0} for i in range(233)]
    out = _baidu.downsample_path(points, limit=40)
    assert len(out) <= 40
    assert out[0] == points[0]
    assert out[-1] == points[-1]
    # 点不够多时原样返回，不做无意义的抽样
    assert _baidu.downsample_path(points[:5], limit=40) == points[:5]


def test_route_path_returns_gcj02_geometry(monkeypatch):
    """折线出参要换回 GCJ-02：百度给的是 BD-09，前端只做最后一次 GCJ->BD。"""
    session = _patch(monkeypatch, [("directionlite/v1/driving", ROUTE_WITH_PATH)])
    payload, error = _baidu.route_path("driving", "30.6598,104.0633", "30.6620,104.0660")
    assert error is None
    assert _baidu.check_status(payload) == ("", "")

    points = payload["result"]["path"]
    assert len(points) == 4
    # 样本里的 104.0633,30.6598 是百度原样的 BD-09；出参必须是它的 GCJ-02
    assert points[0]["lat"] == pytest.approx(30.653599, abs=1e-5)
    assert points[0]["lng"] == pytest.approx(104.056852, abs=1e-5)
    assert points[0] != {"lat": 30.6598, "lng": 104.0633}, "BD-09 不许原样透传"

    params = session.calls[0]["params"]
    assert params["coord_type"] == "bd09ll"
    assert params["ret_coordtype"] == "bd09ll"
    # 入参是 lat,lng（与 path 的 lng,lat 相反）——先换成 BD-09，顺序不变
    assert params["origin"] == "30.665907,104.069769"


def test_route_path_without_steps_returns_empty_list(monkeypatch):
    """``DRIVING_OK`` 没有 steps：这是"接口成功但没有几何"的情形，交给上层判 no_geometry。"""
    _patch(monkeypatch, [("directionlite/v1/driving", DRIVING_OK)])
    payload, error = _baidu.route_path("driving", "30.630,104.142", "30.669,104.058")
    assert error is None
    assert _baidu.check_status(payload) == ("", "")
    assert payload["result"]["path"] == []


def test_route_path_refuses_transit(monkeypatch):
    """公交的 steps 结构与驾车不同（含 buslines / 上下车站），折线要另解析一层。"""
    payload, error = _baidu.route_path("transit", "30.6,104.0", "30.7,104.1")
    assert payload is None
    assert "unsupported mode for path" in error


def test_route_path_keeps_quota_status_for_the_caller(monkeypatch):
    """额度用尽时要把**原始 payload** 交回去，让门面按错误码分类。

    自己造一句"失败"的话，前端的 reason 就只剩一个笼统值，
    ``302``（今天没了）与 ``240``（服务没勾）会被混成同一件事。
    """
    _patch(monkeypatch, [("directionlite/v1/driving", {"status": 302, "message": "配额超限"})])
    payload, error = _baidu.route_path("driving", "30.6,104.0", "30.7,104.1")
    assert error is None, "业务失败不是异常，要走 status"
    assert payload["status"] == 302
    assert _baidu.check_status(payload)[0]


def test_geo_route_path_goes_through_facade(monkeypatch):
    """门面要能取折线，并且标上 ``_provider``（错误码表靠它选）。"""
    _patch(monkeypatch, [("directionlite/v1/walking", ROUTE_WITH_PATH)])
    payload, error = _geo.route_path("walking", "30.6598,104.0633", "30.6620,104.0660")
    assert error is None
    assert payload["_provider"] == "baidu"
    assert _geo.source_name(payload) == "baidu_lbs"
    assert _geo.outcome_of(payload) == "", "成功时 outcome 是空串"


# ----------------------------------------------------------------------
# 七、公交换乘链（``segments``）—— 只报线路，**不含几何**
# ----------------------------------------------------------------------

#: 百度公交原始形状。判定乘车段的依据是**有没有 ``buslines``**，
#: 不是 ``type`` 那个数字 —— 各版本含义不一致，猜错会把地铁讲成步行。
#:
#: 第二个 ride 段刻意用 ``wname``（老版本写法）而不是 ``name``：
#: 站名取不到就等于让用户猜在哪站下车。
TRANSIT_OK = {
    "status": 0,
    "result": {
        "routes": [
            {
                "distance": 5400,
                "duration": 1500,  # 25 分钟（秒）
                "steps": [
                    {
                        "instruction": "从天府广场步行至地铁站，约 300 米",
                        "distance": 300,
                        "duration": 240,
                        "path": "104.0633,30.6598;104.0640,30.6601",
                    },
                    {
                        "duration": 660,
                        "buslines": [
                            {
                                "busline_name": "地铁1号线",
                                "depart_stop": {"name": "天府广场"},
                                "arrive_stop": {"name": "省体育馆"},
                                "stop_num": 4,
                            }
                        ],
                    },
                    {
                        "duration": 300,
                        "buslines": [
                            {
                                "busline_name": "82路",
                                "depart_stop": {"wname": "省体育馆站"},
                                "arrive_stop": {"wname": "锦里站"},
                                "stop_num": 3,
                            }
                        ],
                    },
                ],
            }
        ]
    },
}


def test_transit_segments_name_the_lines(monkeypatch):
    """公交要能说出"坐几号线、在哪上、在哪下"，而不是只有一个总时长。"""
    _patch(monkeypatch, [("directionlite/v1/transit", TRANSIT_OK)])
    data = json.loads(map_tools.plan_route("30.630,104.142", "30.669,104.058", "transit"))

    assert data["duration_minutes"] == 25
    assert data["transfer_count"] == 1, "两段乘车 = 换乘一次"
    assert [seg["kind"] for seg in data["segments"]] == ["walk", "ride", "ride"]

    walk = data["segments"][0]
    assert walk["distance_meters"] == 300
    assert "步行" in walk["text"]

    subway = data["segments"][1]
    assert subway["line"] == "地铁1号线"
    assert subway["from_stop"] == "天府广场"
    assert subway["to_stop"] == "省体育馆"
    assert subway["stop_count"] == 4
    assert subway["duration_minutes"] == 11
    assert subway["subway"] is True

    bus = data["segments"][2]
    assert bus["line"] == "82路"
    # 老版本字段名 wname 也要认 —— 认不出就是让用户猜在哪站下
    assert bus["from_stop"] == "省体育馆站"
    assert "subway" not in bus, "公交不是地铁，不挂这个标签"


def test_transit_segments_carry_no_geometry(monkeypatch):
    """换乘链里**不许有坐标/折线**。

    一条公交方案上百个点，进模型上下文就是几万 token 的噪音，而模型只念站名。
    画线是 ``route_path`` 那条通路的事（当前不支持公交）。
    """
    _patch(monkeypatch, [("directionlite/v1/transit", TRANSIT_OK)])
    data = json.loads(map_tools.plan_route("30.630,104.142", "30.669,104.058", "transit"))
    blob = json.dumps(data["segments"], ensure_ascii=False)
    assert "path" not in blob
    assert "location" not in blob


def test_transit_direct_ride_has_zero_transfers(monkeypatch):
    """直达要说"0 次换乘"，而不是省掉这个字段让人自己数。"""
    direct = {
        "status": 0,
        "result": {
            "routes": [
                {
                    "distance": 3000,
                    "duration": 900,
                    "steps": [
                        {
                            "duration": 900,
                            "buslines": [
                                {
                                    "busline_name": "地铁2号线",
                                    "depart_stop": {"name": "春熙路"},
                                    "arrive_stop": {"name": "天府广场"},
                                    "stop_num": 2,
                                }
                            ],
                        }
                    ],
                }
            ]
        },
    }
    _patch(monkeypatch, [("directionlite/v1/transit", direct)])
    data = json.loads(map_tools.plan_route("30.630,104.142", "30.669,104.058", "transit"))
    assert data["transfer_count"] == 0
    assert len(data["segments"]) == 1


def test_transit_without_buslines_still_reports_the_summary(monkeypatch):
    """**降级而不是报错**：有些线路只给汇总不给换乘细节。

    此时 `distance/duration` 照给，`segments` 干脆不出现 —— 出现一个空数组
    会让下游以为"查到了但没有换乘"，那是另一种谎。
    """
    summary_only = {
        "status": 0,
        "result": {"routes": [{"distance": 4200, "duration": 1200, "steps": []}]},
    }
    _patch(monkeypatch, [("directionlite/v1/transit", summary_only)])
    data = json.loads(map_tools.plan_route("30.630,104.142", "30.669,104.058", "transit"))
    assert data["distance_meters"] == 4200
    assert data["duration_minutes"] == 20
    assert "segments" not in data
    assert "error" not in data


def test_transit_segments_are_capped_and_flagged(monkeypatch):
    """换乘十几次的方案对用户没意义，但**截断要说出来**，不能静默丢。"""
    rides = [
        {
            "duration": 120,
            "buslines": [
                {
                    "busline_name": f"{index}路",
                    "depart_stop": {"name": f"A{index}"},
                    "arrive_stop": {"name": f"B{index}"},
                    "stop_num": 1,
                }
            ],
        }
        for index in range(20)
    ]
    payload = {
        "status": 0,
        "result": {"routes": [{"distance": 9000, "duration": 2400, "steps": rides}]},
    }
    _patch(monkeypatch, [("directionlite/v1/transit", payload)])
    data = json.loads(map_tools.plan_route("30.630,104.142", "30.669,104.058", "transit"))
    assert len(data["segments"]) == _baidu.MAX_TRANSIT_SEGMENTS
    assert data["truncated"] is True
    assert data["transfer_count"] == _baidu.MAX_TRANSIT_SEGMENTS - 1


def test_driving_never_carries_segments(monkeypatch):
    """驾车/步行**不加**这个字段：它们没有换乘，凭空多一个空数组让契约变模糊。"""
    _patch(monkeypatch, [("directionlite/v1/driving", TRANSIT_OK)])
    data = json.loads(map_tools.plan_route("30.630,104.142", "30.669,104.058", "driving"))
    assert data["distance_meters"] == 5400
    assert "segments" not in data


@pytest.mark.parametrize("steps", [None, "坏数据", [], [None, 3, "x"], [{}]])
def test_parse_transit_steps_never_raises(steps):
    """结构变了就返回空链 —— 公交解析失败不能让整条路线消失。"""
    plan = _baidu.parse_transit_steps(steps)
    assert plan["segments"] == []
    assert plan["transfer_count"] == 0
