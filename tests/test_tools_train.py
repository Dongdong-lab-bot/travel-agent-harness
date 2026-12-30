"""``search_train``（12306 火车票）的离线测试。

**全程不联网、不需要 Key**：所有网络出入口都替换成假 Session。
真实联网在 ``examples/train_smoke.py`` 与验收 W5 里跑。

这里最重要的一组用例是 **席别下标**（``test_parse_tickets_*``）。
余票是"竖线分隔串"，靠着下标取值，**下标错一位就会把"一等座"读成"二等座"**，
而工具本身不会报错 —— 只会安安静静地给出错误数据。
所以这里用两趟真实车型（G 高铁 / Z 普速）的字段做样本，把下标钉死。
"""

from __future__ import annotations

import json
from datetime import date as _date
from datetime import timedelta

import pytest

from agent_harness.tools import train

#: 用例统一用**未来日期**。
#:
#: 这里原来到处写死 ``"2026-10-20"``，到期之后 16 条用例集体变红，
#: 报的是业务代码自己的 ``TrainError: date is in the past`` ——
#: **测试跟着日历腐烂**，而实现一行没错。改成"今天 +7 天"，
#: 落在 12306 的 14 天预售期（``train.MAX_ADVANCE_DAYS``）之内。
#: 纯解析用例（``normalize_date``）仍用字面量：它们测的是格式，不是日期。
TRAVEL_DATE = (_date.today() + timedelta(days=7)).isoformat()

# ----------------------------------------------------------------------
# 假对象
# ----------------------------------------------------------------------


class FakeResponse:
    def __init__(self, text: str = "", status_code: int = 200):
        self.text = text
        self.status_code = status_code
        self.content = text.encode("utf-8")

    def json(self):  # noqa: D401 —— 假对象，用不到
        return json.loads(self.text)


class FakeSession:
    """按 url 片段路由的假 Session。路由值为 FakeResponse 或异常实例。"""

    def __init__(self, routes: list[tuple[str, object]]):
        self.routes = routes
        self.calls: list[dict] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, params: dict | None = None, timeout=None, headers=None):
        self.calls.append({"url": url, "params": dict(params or {})})
        for fragment, behavior in self.routes:
            if fragment in url:
                if isinstance(behavior, Exception):
                    raise behavior
                return behavior
        raise AssertionError(f"未预置该 url 的响应: {url}")


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """每个用例都从干净的缓存/节流状态出发。

    ``MIN_REQUEST_INTERVAL`` 必须清零 —— 否则每个用例都要真睡 0.4 秒。
    """
    train.clear_station_cache()
    monkeypatch.setattr(train, "MIN_REQUEST_INTERVAL", 0.0)
    yield
    train.clear_station_cache()


def _patch(monkeypatch, routes: list[tuple[str, object]]) -> FakeSession:
    session = FakeSession(routes)
    monkeypatch.setattr(train, "build_session", lambda: session)
    return session


# ----------------------------------------------------------------------
# 样本数据
# ----------------------------------------------------------------------

#: 真实格式的站名字典（片段取自 station_name.js 的真实结构）
STATION_JS = (
    "var station_names ='"
    "@bjb|北京北|VAP|beijingbei|bjb|0|0357|北京|||"
    "@bjd|北京东|BOP|beijingdong|bjd|1|0357|北京|||"
    "@bji|北京|BJP|beijing|bji|2|0357|北京|||"
    "@ftp|北京丰台|FTP|beijingfengtai|ftp|3|0357|北京|||"
    "@vnp|北京南|VNP|beijingnan|vnp|4|0357|北京|||"
    "@shh|上海|SHH|shanghai|shh|5|0357|上海|||"
    "@aoh|上海虹桥|AOH|shanghaihongqiao|aoh|6|0357|上海|||"
    "@hzh|杭州|HZH|hangzhou|hzh|7|0357|杭州|||"
    "@hzh|杭州东|HGH|hangzhoudong|hgh|8|0357|杭州|||"
    "'"
)


def make_row(
    code: str,
    *,
    train_no: str = "240000G54700",
    from_code: str = "VNP",
    to_code: str = "AOH",
    start: str = "06:18",
    arrive: str = "12:11",
    duration: str = "05:53",
    seats: dict[int, str] | None = None,
    from_no: str = "01",
    to_no: str = "13",
    seat_types: str = "9MOO",
    day: str = "20261020",
    yp_info: str = "",
) -> str:
    """按 12306 的"竖线分隔"格式造一行真实结构的记录。

    只填必要的下标，其余留空 —— 这样"下标对不对"在测试里是一眼可见的，
    而不是藏在某个巨大的字面量里。
    """
    fields = [""] * 40
    fields[2] = train_no  # 内部车次号（票价接口要用）
    fields[3] = code  # 车次
    fields[4] = from_code  # 始发站电码
    fields[5] = to_code  # 终到站电码
    fields[6] = from_code  # 本段上车站电码
    fields[7] = to_code  # 本段下车站电码
    fields[8] = start
    fields[9] = arrive
    fields[10] = duration
    fields[11] = "Y"
    fields[13] = day
    fields[16] = from_no
    fields[17] = to_no
    fields[35] = seat_types
    fields[39] = yp_info  # 余票行自带的票价串（yp_info_new）
    for index, value in (seats or {}).items():
        fields[index] = value
    return "|".join(fields)


#: G547（高铁）真实席位分布：无座 / 二等座 / 一等座 / 商务座
G_SEATS = {26: "无", 30: "有", 31: "有", 32: "3"}
#: Z281（直特）真实席位分布：软卧 / 无座 / 硬卧 / 硬座
Z_SEATS = {23: "无", 26: "无", 28: "无", 29: "无"}

STATION_MAP = {"VNP": "北京南", "AOH": "上海虹桥"}


def query_payload(rows: list[str], station_map: dict | None = None) -> str:
    return json.dumps(
        {
            "httpstatus": 200,
            "data": {"result": rows, "map": station_map if station_map is not None else STATION_MAP},
            "messages": "",
            "status": True,
        },
        ensure_ascii=False,
    )


PRICE_PAYLOAD = json.dumps(
    {
        "httpstatus": 200,
        "data": {
            "WZ": "\u00a5553.0",
            "OT": [],
            "train_no": "240000G54700",
            "A9": "\u00a51995.0",
            "9": "19950",
            "M": "\u00a5929.0",
            "O": "\u00a5553.0",
        },
        "messages": "",
        "status": True,
    },
    ensure_ascii=False,
)


# ----------------------------------------------------------------------
# 1) 站名字典解析
# ----------------------------------------------------------------------


def test_parse_station_js_maps_name_and_code():
    by_name, by_code = train._parse_station_js(STATION_JS)
    assert by_name["北京"] == "BJP"
    assert by_name["上海虹桥"] == "AOH"
    assert by_code["HGH"] == "杭州东"


def test_parse_station_js_ignores_garbage():
    by_name, by_code = train._parse_station_js("not a station file at all")
    assert by_name == {} and by_code == {}


# ----------------------------------------------------------------------
# 2) 站名解析
# ----------------------------------------------------------------------


def test_resolve_station_accepts_telecode():
    by_name, by_code = train._parse_station_js(STATION_JS)
    assert train.resolve_station("bjp", by_name, by_code) == ("BJP", "北京")


def test_resolve_station_exact_name():
    by_name, by_code = train._parse_station_js(STATION_JS)
    assert train.resolve_station("杭州东", by_name, by_code) == ("HGH", "杭州东")


def test_resolve_station_strips_suffix():
    """"北京站"、"杭州市" 都要能命中 —— 用户不会按字典的写法输入。"""
    by_name, by_code = train._parse_station_js(STATION_JS)
    assert train.resolve_station("北京站", by_name, by_code)[0] == "BJP"
    assert train.resolve_station("杭州市", by_name, by_code)[0] == "HZH"


def test_resolve_station_unique_substring():
    """字典里只有"杭州东"、用户写"杭州东"时能救回来（唯一匹配才允许）。"""
    by_name, by_code = train._parse_station_js(
        "@hgh|杭州东|HGH|hangzhoudong|hgh|0|0571|杭州|||"
    )
    assert train.resolve_station("杭州", by_name, by_code) == ("HGH", "杭州东")


def test_resolve_station_ambiguity_lists_candidates():
    """匹配到多个车站时必须报错并列出候选，不能静默挑一个 ——
    那会把用户送到别的车站去。"""
    by_name, by_code = train._parse_station_js(STATION_JS)
    with pytest.raises(ValueError) as excinfo:
        train.resolve_station("海", by_name, by_code)
    message = str(excinfo.value)
    assert "车站不明确" in message
    assert "上海" in message  # 候选要列出来，模型才有机会自查


def test_resolve_station_single_candidate_is_accepted():
    """只有一个候选时可以直接用 —— 这正是"杭州"能救回"杭州东"的原因。"""
    by_name, by_code = train._parse_station_js(STATION_JS)
    assert train.resolve_station("杭州东", by_name, by_code) == ("HGH", "杭州东")


def test_resolve_station_unknown():
    by_name, by_code = train._parse_station_js(STATION_JS)
    with pytest.raises(ValueError) as excinfo:
        train.resolve_station("霍格沃茨", by_name, by_code)
    assert "未知车站" in str(excinfo.value)


def test_resolve_station_empty():
    by_name, by_code = train._parse_station_js(STATION_JS)
    with pytest.raises(ValueError):
        train.resolve_station("   ", by_name, by_code)


# ----------------------------------------------------------------------
# 3) 日期归一化
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-10-20", "2026-10-20"),
        ("2026/10/20", "2026-10-20"),
        ("20261020", "2026-10-20"),
        ("2026\u5e7410\u670820\u65e5", "2026-10-20"),
    ],
)
def test_normalize_date_formats(raw, expected):
    assert train.normalize_date(raw) == expected


@pytest.mark.parametrize(
    ("raw", "offset"),
    [("today", 0), ("\u4eca\u5929", 0), ("tomorrow", 1), ("\u660e\u5929", 1), ("\u540e\u5929", 2)],
)
def test_normalize_date_relative(raw, offset):
    base = _date(2026, 10, 14)
    result = train.normalize_date(raw, today=base)
    assert result == _date.fromordinal(base.toordinal() + offset).isoformat()


def test_normalize_date_month_day_without_year():
    base = _date(2026, 10, 14)
    assert train.normalize_date("11\u67085\u65e5", today=base) == "2026-11-05"


def test_normalize_date_rejects_garbage():
    with pytest.raises(ValueError):
        train.normalize_date("下周三")


# ----------------------------------------------------------------------
# 4) 席别下标（本文件最重要的一组 —— 防"下标错一位"）
# ----------------------------------------------------------------------


def test_parse_tickets_highspeed_seat_indices():
    """G 车：下标 30/31/32 必须是 二等座/一等座/商务座。

    若哪天有人"顺手"改了 ``SEAT_FIELDS``，这条会立刻红 —— 这正是它的价值。
    """
    rows = [make_row("G547", seats=G_SEATS, seat_types="9MOO")]
    parsed = train.parse_tickets(rows, STATION_MAP)
    assert len(parsed) == 1
    assert parsed[0]["seats"] == {
        "无座": "无",
        "二等座": "有",
        "一等座": "有",
        "商务座": "3",
    }


def test_parse_tickets_conventional_seat_indices():
    """普速车：下标 23/28/29 必须是 软卧/硬卧/硬座。"""
    rows = [
        make_row(
            "Z281",
            seats=Z_SEATS,
            seat_types="1431",
            start="19:10",
            arrive="08:44",
            duration="13:34",
        )
    ]
    parsed = train.parse_tickets(rows, STATION_MAP)
    assert parsed[0]["seats"] == {"软卧": "无", "无座": "无", "硬卧": "无", "硬座": "无"}


def test_parse_tickets_skips_empty_seat_slots():
    """空串 = 该车次没有这种席别，不该出现在结果里（否则模型会以为"有这种座"）。"""
    rows = [make_row("G1", seats={30: "有"}, seat_types="O")]
    parsed = train.parse_tickets(rows, STATION_MAP)
    assert parsed[0]["seats"] == {"二等座": "有"}


def test_parse_tickets_reads_core_fields():
    rows = [make_row("G547", seats=G_SEATS)]
    train_row = train.parse_tickets(rows, STATION_MAP)[0]
    assert train_row["train_no"] == "G547"
    assert train_row["from_station"] == "北京南"
    assert train_row["to_station"] == "上海虹桥"
    assert train_row["depart_time"] == "06:18"
    assert train_row["arrive_time"] == "12:11"
    assert train_row["duration"] == "05:53"
    # 这一条走的是 ``make_row`` 里写死的 ``day="20261020"``，**不经过日期校验**
    # （``parse_tickets`` 只做解析），所以这里断言字面量，不用 ``TRAVEL_DATE``。
    assert train_row["date"] == "2026-10-20"
    assert train_row["bookable_online"] is True


def test_parse_tickets_falls_back_to_code_when_map_missing():
    rows = [make_row("G547", seats=G_SEATS)]
    parsed = train.parse_tickets(rows, {})
    assert parsed[0]["from_station"] == "VNP"


def test_parse_tickets_ignores_short_rows():
    """字段不足的记录直接跳过，不能让下标越界炸掉整次查询。"""
    assert train.parse_tickets(["G547|too|short"], {}) == []


def test_parse_tickets_empty_input():
    assert train.parse_tickets([], {}) == []
    assert train.parse_tickets(None, {}) == []


# ----------------------------------------------------------------------
# 5) 票价解析
# ----------------------------------------------------------------------


def test_parse_price_payload_strips_a_prefix():
    """``A9`` 与 ``9`` 指同一个席别，都要归一到"商务座"。"""
    payload = {"A9": "\u00a51995.0", "9": "19950", "M": "\u00a5929.0", "O": "\u00a5553.0"}
    prices = train.parse_price_payload(payload)
    assert prices["商务座"] == "\uffe51995.0"
    assert prices["一等座"] == "\uffe5929.0"
    assert prices["二等座"] == "\uffe5553.0"


def test_parse_price_payload_normalizes_to_fullwidth_currency():
    """半角货币符号（12306 原样返回的）必须归一成全角，否则 cp936 控制台显示成 ?。

    这条用例锁住的是"能不能在中文 cmd 里看见金额"，不是格式洁癖。
    """
    prices = train.parse_price_payload({"O": "\u00a5553.0"})
    assert prices["二等座"] == "\uffe5553.0"
    assert "\u00a5" not in prices["二等座"]
    assert prices["二等座"].encode("cp936")  # 不抛异常即通过


def test_parse_price_payload_ignores_non_yen_values():
    """只认带货币符号的值。``"9": "19950"`` 不是价格，不能被当成 19950 元。"""
    prices = train.parse_price_payload(
        {"9": "19950", "OT": [], "train_no": "240000G54700"}
    )
    assert prices == {}


def test_parse_price_payload_keeps_unknown_code_visible():
    """"不认识的席别代码要原样回传，不能瞎猜成某个中文名。"""
    prices = train.parse_price_payload({"AZ": "\u00a5123.0"})
    assert prices == {"席别代码Z": "\uffe5123.0"}


def test_parse_price_payload_handles_empty():
    assert train.parse_price_payload({}) == {}
    assert train.parse_price_payload(None) == {}


# ----------------------------------------------------------------------
# 6) search_train：输入校验与错误路径
# ----------------------------------------------------------------------


def test_search_train_rejects_empty_from():
    result = json.loads(train.search_train("", "上海", TRAVEL_DATE))
    assert "empty from_station" in result["error"]


def test_search_train_rejects_past_date(monkeypatch):
    _patch(monkeypatch, [("station_name.js", FakeResponse(STATION_JS))])
    result = json.loads(train.search_train("北京", "上海", "2020-01-01"))
    assert "in the past" in result["error"]
    assert "today" in result


def test_search_train_rejects_date_beyond_window(monkeypatch):
    """超预售期必须**本地**拦下：省一次请求，也少一次被限流的机会。"""
    session = _patch(monkeypatch, [("station_name.js", FakeResponse(STATION_JS))])
    result = json.loads(train.search_train("北京", "上海", "2099-01-01"))
    assert "booking window" in result["error"]
    assert result["max_advance_days"] == train.MAX_ADVANCE_DAYS
    # 站名字典请求之外不该再发请求
    assert all("leftTicket/query" not in call["url"] for call in session.calls)


def test_search_train_rejects_bad_date_format(monkeypatch):
    _patch(monkeypatch, [("station_name.js", FakeResponse(STATION_JS))])
    result = json.loads(train.search_train("北京", "上海", "下周三"))
    assert "TrainError" in result["error"]


def test_search_train_rejects_unknown_station(monkeypatch):
    _patch(monkeypatch, [("station_name.js", FakeResponse(STATION_JS))])
    result = json.loads(train.search_train("霍格沃茨", "上海", TRAVEL_DATE))
    assert "未知车站" in result["error"]


def test_search_train_rejects_same_station(monkeypatch):
    session = _patch(
        monkeypatch,
        [("station_name.js", FakeResponse(STATION_JS))],
    )
    result = json.loads(train.search_train("上海", "SHH", TRAVEL_DATE))
    assert "same station" in result["error"]
    assert all("leftTicket/query" not in call["url"] for call in session.calls)


def test_search_train_reports_station_dictionary_failure(monkeypatch):
    _patch(monkeypatch, [("station_name.js", RuntimeError("boom"))])
    result = json.loads(train.search_train("北京", "上海", TRAVEL_DATE))
    assert "station dictionary unavailable" in result["error"]


def test_search_train_detects_12306_error_page(monkeypatch):
    """12306 用 HTML 错误页表示失败 —— 必须认得出来并给出可行动的提示。

    这个页面同时对应"超预售期"和"被限流"两种情况，所以提示里两者都要提。
    """
    _patch(
        monkeypatch,
        [
            ("station_name.js", FakeResponse(STATION_JS)),
            ("leftTicket/init", FakeResponse("<html>init</html>")),
            (
                "leftTicket/query",
                FakeResponse(
                    "<!DOCTYPE html><html><head><title>铁路客户服务中心</title></head>"
                    "<body>网络可能存在问题，请您重试一下！</body></html>"
                ),
            ),
        ],
    )
    result = json.loads(train.search_train("北京", "上海", TRAVEL_DATE))
    assert "refused the query" in result["error"]
    assert "too fast" in result["hint"]


def test_search_train_reports_non_json_body(monkeypatch):
    _patch(
        monkeypatch,
        [
            ("station_name.js", FakeResponse(STATION_JS)),
            ("leftTicket/init", FakeResponse("<html>init</html>")),
            ("leftTicket/query", FakeResponse("plain text, not json")),
        ],
    )
    result = json.loads(train.search_train("北京", "上海", TRAVEL_DATE))
    assert "TrainError" in result["error"]


def test_search_train_reports_session_start_failure(monkeypatch):
    """拿不到 Cookie 就要停：没有 JSESSIONID，余票接口必然查不通。"""
    _patch(
        monkeypatch,
        [
            ("station_name.js", FakeResponse(STATION_JS)),
            ("leftTicket/init", RuntimeError("connection reset")),
        ],
    )
    result = json.loads(train.search_train("北京", "上海", TRAVEL_DATE))
    assert "could not start a 12306 session" in result["error"]


# ----------------------------------------------------------------------
# 7) search_train：正常路径
# ----------------------------------------------------------------------


def _happy_routes(rows: list[str] | None = None) -> list[tuple[str, object]]:
    # 注意用 `is None` 而不是 `or` —— 空列表是合法输入（"这天没有直达车"），
    # 用 `or` 会把它悄悄换成默认值，测出来的就不是真实行为了。
    if rows is None:
        rows = [make_row("G547", seats=G_SEATS)]
    return [
        ("station_name.js", FakeResponse(STATION_JS)),
        ("leftTicket/init", FakeResponse("<html>init</html>")),
        (
            "leftTicket/queryTicketPrice",
            FakeResponse(PRICE_PAYLOAD),
        ),
        ("leftTicket/query", FakeResponse(query_payload(rows))),
    ]


def test_search_train_returns_trains(monkeypatch):
    _patch(monkeypatch, _happy_routes())
    result = json.loads(train.search_train("北京", "上海", TRAVEL_DATE))
    assert result["count"] == 1
    assert result["trains"][0]["train_no"] == "G547"
    assert result["source"] == "12306.cn"
    # 内部字段不能泄漏给模型
    assert "_internal" not in result["trains"][0]
    # 没要票价时，应提示模型怎么拿价
    assert "with_price=true" in result["price_hint"]


def test_search_train_with_price_merges_prices(monkeypatch):
    _patch(monkeypatch, _happy_routes())
    result = json.loads(
        train.search_train("北京", "上海", TRAVEL_DATE, with_price=True)
    )
    assert result["prices_fetched"] == 1
    assert result["trains"][0]["prices"]["二等座"] == "\uffe5553.0"
    assert result["trains"][0]["prices"]["商务座"] == "\uffe51995.0"


#: 2027-01-05 深圳北→杭州东 G270 的真实 yp_info_new（实测 2026-12-30）
G270_YP_INFO = "9249200011M123900021O077500021O077503000"


def test_parse_inline_prices_decodes_yp_info_new():
    prices = train.parse_inline_prices(G270_YP_INFO)
    assert prices["商务座"] == "\uffe52492.0"
    assert prices["一等座"] == "\uffe51239.0"
    assert prices["二等座"] == "\uffe5775.0"
    # 第 7 位标记 3 = 无座，价格与二等座相同
    assert prices["无座"] == "\uffe5775.0"


def test_parse_inline_prices_handles_empty_and_garbage():
    assert train.parse_inline_prices("") == {}
    assert train.parse_inline_prices(None) == {}
    assert train.parse_inline_prices("short") == {}
    # 全 0 价格视为没有票价
    assert train.parse_inline_prices("O000000000") == {}


def test_search_train_with_price_prefers_inline_fares(monkeypatch):
    """余票行自带票价时直接用，不再请求 queryTicketPrice（该接口现在常返回空）。"""
    rows = [make_row("G270", seats=G_SEATS, yp_info=G270_YP_INFO)]
    session = _patch(monkeypatch, _happy_routes(rows))
    result = json.loads(
        train.search_train("北京", "上海", TRAVEL_DATE, with_price=True)
    )
    assert result["prices_fetched"] == 1
    assert result["trains"][0]["prices"]["二等座"] == "\uffe5775.0"
    assert "price_note" not in result
    assert not [c for c in session.calls if "queryTicketPrice" in c["url"]]


def test_search_train_reports_zero_fares_honestly(monkeypatch):
    """票价接口返回空 data 时，说明没拿到价，不能谎称「只查了前几趟」。"""
    empty_price = FakeResponse(json.dumps({"httpstatus": 200, "data": {}, "status": True}))
    routes = [
        ("station_name.js", FakeResponse(STATION_JS)),
        ("leftTicket/init", FakeResponse("<html>init</html>")),
        ("leftTicket/queryTicketPrice", empty_price),
        ("leftTicket/query", FakeResponse(query_payload([make_row("G547", seats=G_SEATS)]))),
    ]
    _patch(monkeypatch, routes)
    result = json.loads(
        train.search_train("北京", "上海", TRAVEL_DATE, with_price=True)
    )
    assert result["prices_fetched"] == 0
    assert "did not return fares" in result["price_note"]
    assert "first 1 trains only" not in result["price_note"]


def test_search_train_without_price_does_not_expose_inline_fares(monkeypatch):
    rows = [make_row("G270", seats=G_SEATS, yp_info=G270_YP_INFO)]
    _patch(monkeypatch, _happy_routes(rows))
    result = json.loads(train.search_train("北京", "上海", TRAVEL_DATE))
    assert "prices" not in result["trains"][0]
    assert "with_price=true" in result["price_hint"]
    assert "_internal" not in result["trains"][0]


def test_search_train_price_failure_is_not_fatal(monkeypatch):
    """票价拿不到不该毁掉余票结果 —— 余票本身已经很有用。"""
    routes = [
        ("station_name.js", FakeResponse(STATION_JS)),
        ("leftTicket/init", FakeResponse("<html>init</html>")),
        ("leftTicket/queryTicketPrice", RuntimeError("price endpoint down")),
        ("leftTicket/query", FakeResponse(query_payload([make_row("G547", seats=G_SEATS)]))),
    ]
    _patch(monkeypatch, routes)
    result = json.loads(
        train.search_train("北京", "上海", TRAVEL_DATE, with_price=True)
    )
    assert result["count"] == 1
    assert result["prices_fetched"] == 0
    assert "prices" not in result["trains"][0]


def test_search_train_price_uses_dashed_date(monkeypatch):
    """票价请求的 ``train_date`` 必须是 ``YYYY-MM-DD``。

    实测同一个接口传 ``20261020`` 会返回 HTML 错误页 —— 这个坑很隐蔽，
    所以专门锁一条用例。
    """
    session = _patch(monkeypatch, _happy_routes())
    train.search_train("北京", "上海", TRAVEL_DATE, with_price=True)
    price_calls = [c for c in session.calls if "queryTicketPrice" in c["url"]]
    assert price_calls, "没有发出票价请求"
    assert price_calls[0]["params"]["train_date"] == TRAVEL_DATE


def test_search_train_respects_max_results(monkeypatch):
    rows = [make_row(f"G{i}", seats={30: "有"}) for i in range(1, 11)]
    _patch(monkeypatch, _happy_routes(rows))
    result = json.loads(train.search_train("北京", "上海", TRAVEL_DATE, max_results=3))
    assert result["count"] == 3


def test_search_train_filters_by_earliest_depart(monkeypatch):
    rows = [
        make_row("G1", start="06:30", seats={30: "有"}),
        make_row("G5", start="07:40", seats={30: "有"}),
    ]
    _patch(monkeypatch, _happy_routes(rows))
    result = json.loads(
        train.search_train("北京", "上海", TRAVEL_DATE, earliest_depart="07:00")
    )
    assert result["count"] == 1
    assert result["trains"][0]["train_no"] == "G5"
    assert result["filtered_out_by_depart_time"] == 1


def test_search_train_empty_result_is_not_an_error(monkeypatch):
    """查不到车是**正常结果**，不是错误 —— 要引导模型找中转或换日期。"""
    _patch(monkeypatch, _happy_routes(rows=[]))
    result = json.loads(train.search_train("北京", "上海", TRAVEL_DATE))
    assert result["count"] == 0
    assert "trains" in result
    assert "no direct train" in result["note"].lower()
    assert "error" not in result


def test_search_train_caches_station_dictionary(monkeypatch):
    """站名字典约 3400 条、169 KB，同进程内不该反复下载。"""
    session = _patch(monkeypatch, _happy_routes())
    train.search_train("北京", "上海", TRAVEL_DATE)
    train.search_train("北京", "上海", TRAVEL_DATE)
    station_calls = [c for c in session.calls if "station_name.js" in c["url"]]
    assert len(station_calls) == 1


def test_search_train_station_resolution_uses_codes(monkeypatch):
    session = _patch(monkeypatch, _happy_routes())
    train.search_train("北京站", "上海虹桥", TRAVEL_DATE)
    query_calls = [c for c in session.calls if "leftTicket/query" in c["url"]]
    assert query_calls[0]["params"]["leftTicketDTO.from_station"] == "BJP"
    assert query_calls[0]["params"]["leftTicketDTO.to_station"] == "AOH"


# ----------------------------------------------------------------------
# 8) 小工具
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("7", "07:00"), ("07:00", "07:00"), ("7:5", "07:05"), ("23:59", "23:59"), ("", "")],
)
def test_normalize_hhmm(raw, expected):
    assert train._normalize_hhmm(raw) == expected


@pytest.mark.parametrize("raw", ["24:00", "7:60", "morning", "abc"])
def test_normalize_hhmm_invalid(raw):
    assert train._normalize_hhmm(raw) == ""


def test_tool_is_registered():
    from agent_harness.tools import build_default_registry

    registry = build_default_registry()
    assert "search_train" in registry.names()
    spec = registry.get("search_train")
    assert spec.parameters["required"] == ["from_station", "to_station", "date"]


# ----------------------------------------------------------------------
# 9) 官方跳转链接（FR-31）：搜到没搜到都要给，且只跳转不售票
# ----------------------------------------------------------------------


def test_train_booking_url_matches_the_official_query_page_format():
    """参数口径对齐 12306 查询页的实际用法（``linktypeid/fs/ts/date/flag``）。"""
    url = train.train_booking_url("北京", "BJP", "上海", "SHH", TRAVEL_DATE)
    assert url.startswith("https://kyfw.12306.cn/otn/leftTicket/init?")
    assert "linktypeid=dc" in url
    assert f"date={TRAVEL_DATE}" in url
    assert "flag=N,N,Y" in url


def test_train_booking_url_keeps_the_comma_literal():
    """站名与电码之间的**逗号必须保持字面量**。

    官方页面按第一个逗号切分站名/电码；用默认的 ``urlencode``（``quote_plus``）
    会把它转成 ``%2C``。中文站名转义成百分号编码是正常的、也是必需的，
    但逗号不行 —— 所以这条断言只看逗号，不看汉字。
    """
    url = train.train_booking_url("成都东", "ICW", "西安北", "EAY", "2026-10-22")
    assert ",ICW" in url and ",EAY" in url
    assert "%2C" not in url
    assert " " not in url
    # 中文站名要转义（原样塞进 URL 反而不合法）
    assert "%E6%88%90%E9%83%BD%E4%B8%9C" in url


def test_search_train_returns_booking_url(monkeypatch):
    _patch(monkeypatch, _happy_routes())
    result = json.loads(train.search_train("北京", "上海", TRAVEL_DATE))
    assert "leftTicket/init" in result["booking_url"]
    assert "BJP" in result["booking_url"] and "SHH" in result["booking_url"]
    assert "不售票" in result["booking_note"]


def test_search_train_returns_booking_url_even_without_trains(monkeypatch):
    """没有直达车也要给入口 —— 用户可以自己去中转。"""
    _patch(monkeypatch, _happy_routes(rows=[]))
    result = json.loads(train.search_train("北京", "上海", TRAVEL_DATE))
    assert result["count"] == 0
    assert "leftTicket/init" in result["booking_url"]
    assert "booking_note" in result


# ----------------------------------------------------------------------
# 10) 12306 官方中转（search_transfer / parse_transfer_plans）
# ----------------------------------------------------------------------

#: 真实中转响应里一条腿的字段结构（只列用到的，其余留空）。
#: 注意 seat 字段是 ``*_num``，缺席别时是 ``--`` 而不是空串。
def transfer_leg(
    code: str,
    *,
    train_no: str = "5l000G601100",
    from_name: str = "北京南",
    to_name: str = "上海虹桥",
    from_code: str = "VNP",
    to_code: str = "AOH",
    start: str = "08:10",
    arrive: str = "12:40",
    duration: str = "04:30",
    day: str = "20261020",
    seats: dict[str, str] | None = None,
) -> dict:
    row = {
        "station_train_code": code,
        "train_no": train_no,
        "from_station_name": from_name,
        "to_station_name": to_name,
        "from_station_telecode": from_code,
        "to_station_telecode": to_code,
        "start_time": start,
        "arrive_time": arrive,
        "lishi": duration,
        "start_train_date": day,
        "swz_num": "--",
        "tz_num": "--",
        "zy_num": "--",
        "ze_num": "--",
        "wz_num": "--",
        "gr_num": "--",
        "rw_num": "--",
        "yw_num": "--",
        "rz_num": "--",
        "yz_num": "--",
    }
    row.update(seats or {})
    return row


def transfer_payload(
    middle_list: list[dict],
    *,
    hubs: list[str] | None = None,
    next_index: int = 0,
    can_query: str = "Y",
) -> str:
    return json.dumps(
        {
            "status": True,
            "httpstatus": 200,
            "data": {
                "middleList": middle_list,
                "middleStationList": hubs if hubs is not None else ["AOH#上海", "SHH#上海"],
                "result_index": next_index,
                "can_query": can_query,
            },
        },
        ensure_ascii=False,
    )


def transfer_plan(
    legs: list[dict],
    *,
    hub: str = "上海虹桥",
    same_station: str = "0",
    same_train: str = "N",
    wait: int = 25,
    total: int = 325,
    start: str = "08:10",
    arrive: str = "13:35",
) -> dict:
    return {
        "middle_station_name": hub,
        "same_station": same_station,
        "same_train": same_train,
        "wait_time_minutes": wait,
        "all_lishi_minutes": total,
        "start_time": start,
        "arrive_time": arrive,
        "fullList": legs,
    }


def test_parse_transfer_plans_reads_both_legs_and_seats():
    plan = transfer_plan(
        [
            transfer_leg("G6011", seats={"ze_num": "有", "zy_num": "12"}),
            transfer_leg("G6023", start="09:05", arrive="13:35", seats={"ze_num": "3"}),
        ]
    )
    plans = train.parse_transfer_plans([plan])
    assert len(plans) == 1
    item = plans[0]
    assert item["hub"] == "上海虹桥"
    assert item["same_station"] is True
    assert item["same_train"] is False
    assert item["wait_minutes"] == 25
    assert item["total_minutes"] == 325
    assert item["depart"] == "08:10" and item["arrive"] == "13:35"
    assert [leg["code"] for leg in item["legs"]] == ["G6011", "G6023"]
    first = item["legs"][0]
    assert first["date"] == "2026-10-20"
    assert first["from_station"] == "北京南" and first["to_station"] == "上海虹桥"
    assert first["seats"] == {"二等座": "有", "一等座": "12"}
    # 没票的席别（--）不能进 seats，否则会被误判成"有票"
    assert "商务座" not in first["seats"]


def test_parse_transfer_plans_marks_cross_city_transfer():
    plan = transfer_plan(
        [transfer_leg("G6011", to_name="广州"), transfer_leg("G6083", from_name="广州南")],
        hub="广州",
        same_station="1",
        wait=63,
    )
    item = train.parse_transfer_plans([plan])[0]
    assert item["same_station"] is False
    assert item["legs"][0]["to_station"] == "广州"
    assert item["legs"][1]["from_station"] == "广州南"


def test_parse_transfer_plans_skips_incomplete_entries():
    assert train.parse_transfer_plans(None) == []
    assert train.parse_transfer_plans("garbage") == []
    # 只有一段腿的条目不是换乘方案
    assert train.parse_transfer_plans([transfer_plan([transfer_leg("G1")])]) == []
    assert train.parse_transfer_plans(["x", {"fullList": "bad"}]) == []


def test_parse_transfer_plans_tolerates_missing_summary_fields():
    leg = transfer_leg("G6011")
    plan = {"fullList": [leg, transfer_leg("G6023")]}
    item = train.parse_transfer_plans([plan])[0]
    assert item["hub"] == ""
    assert item["same_station"] is True
    assert item["same_train"] is False
    assert item["wait_minutes"] is None
    assert item["depart"] == "08:10"
    assert item["arrive"] == "12:40"  # 没有汇总时回退到最后一段腿


def test_search_transfer_uses_official_parameter_names(monkeypatch):
    """中转接口的参数名与余票接口不同；传错 12306 只会回"系统忙"。"""
    session = _patch(
        monkeypatch,
        [
            ("station_name.js", FakeResponse(STATION_JS)),
            ("lcquery/queryG", FakeResponse(transfer_payload([transfer_plan(
                [
                    transfer_leg("G6011", seats={"ze_num": "有"}),
                    transfer_leg("G6023", start="09:05", arrive="13:35"),
                ]
            )]))),
        ],
    )
    result = train.search_transfer("北京", "上海", TRAVEL_DATE)
    assert result["ok"] is True
    assert result["from"] == "北京"
    assert result["to"] == "上海"
    assert result["source"] == "12306.cn"
    assert len(result["plans"]) == 1
    assert result["plans"][0]["legs"][0]["seats"] == {"二等座": "有"}

    call = session.calls[-1]
    params = call["params"]
    assert params["from_station_telecode"] == "BJP"
    assert params["to_station_telecode"] == "SHH"
    assert params["train_date"] == TRAVEL_DATE
    assert params["middle_station"] == ""
    assert params["result_index"] == "0"
    assert params["can_query"] == "Y"
    # 这两个是余票接口的参数名，中转接口传了会报错
    assert "from_station" not in params and "to_station" not in params
    assert "leftTicketDTO.from_station" not in params


def test_search_transfer_resolves_hub_and_returns_paging(monkeypatch):
    session = _patch(
        monkeypatch,
        [
            ("station_name.js", FakeResponse(STATION_JS)),
            (
                "lcquery/queryG",
                FakeResponse(
                    transfer_payload([], hubs=["HGH#杭州东", "bad"], next_index=10, can_query="N")
                ),
            ),
        ],
    )
    result = train.search_transfer("北京", "上海", TRAVEL_DATE, hub="杭州东", result_index=10)
    assert result["ok"] is True
    assert result["plans"] == []
    assert result["hubs"] == ["杭州东"]
    assert result["next_index"] == 10
    assert result["can_query"] is False
    assert session.calls[-1]["params"]["middle_station"] == "HGH"
    assert session.calls[-1]["params"]["result_index"] == "10"


def test_search_transfer_reports_12306_busy_message(monkeypatch):
    _patch(
        monkeypatch,
        [
            ("station_name.js", FakeResponse(STATION_JS)),
            (
                "lcquery/queryG",
                FakeResponse(
                    json.dumps(
                        {"status": False, "errorMsg": "系统忙，请稍后再试！"},
                        ensure_ascii=False,
                    )
                ),
            ),
        ],
    )
    result = train.search_transfer("北京", "上海", TRAVEL_DATE)
    assert result["ok"] is False
    assert "系统忙" in result["error"]


def test_search_transfer_handles_empty_data(monkeypatch):
    _patch(
        monkeypatch,
        [
            ("station_name.js", FakeResponse(STATION_JS)),
            ("lcquery/queryG", FakeResponse(json.dumps({"status": True, "data": None}))),
        ],
    )
    result = train.search_transfer("北京", "上海", TRAVEL_DATE)
    assert result["ok"] is True
    assert result["plans"] == []
    assert result["hubs"] == []
    assert result["can_query"] is False
    assert result["next_index"] is None


def test_search_transfer_rejects_bad_input_without_network(monkeypatch):
    _patch(monkeypatch, [("station_name.js", FakeResponse(STATION_JS))])
    assert train.search_transfer("", "上海", TRAVEL_DATE)["ok"] is False
    assert train.search_transfer("北京", "上海", "not-a-date")["ok"] is False
    assert train.search_transfer("北京", "北京", TRAVEL_DATE)["ok"] is False
    assert train.search_transfer("北京", "上海", "2020-01-01")["ok"] is False
